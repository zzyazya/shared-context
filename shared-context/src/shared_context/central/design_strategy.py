from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from .designs_vault import (
    CentralDesignVaultRepository as CentralGeneratedAssetRepository,
    GeneratedAssetValidationError,
    GeneratedRouteDecision,
)
from ..contracts.design_member import safe_design_member_binding_display
from ..contracts.governance import AuthenticatedPrincipal
from ..contracts.utils import sha256_text


DesignCanonicalDecider = Callable[[dict[str, Any]], GeneratedRouteDecision | Mapping[str, Any]]
DesignArtifactMemberResolver = Callable[
    [Mapping[str, Any], AuthenticatedPrincipal],
    list[dict[str, Any]],
]


DESIGN_PROPOSAL_MAX_BYTES = 512_000
DESIGN_CONTENT_MAX_BYTES = 262_144
DESIGN_FIELD_MAX_BYTES = 32_000
DESIGN_MAX_DEPTH = 8
DESIGN_MAX_ARRAY_ITEMS = 100
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_DESIGN_PROPOSAL_FIELDS = frozenset(
    {
        "proposal_id",
        "proposal_payload_hash",
        "route_scope",
        "resource_type",
        "owner_user_id",
        "origin_endpoint_id",
        "local_resource_id",
        "local_revision",
        "local_content_hash",
        "canonical_resource_id",
        "base_canonical_revision",
        "base_canonical_content_hash",
        "governed_scope_ref",
        "expected_acl_version",
        "observed_scope_lifecycle_epoch",
        "proposed_content_body",
        "route_payload",
        "source_fingerprints",
        "governance_run_id",
        "submitted_at",
        "acl_partition",
    }
)
_DESIGN_ROUTE_PAYLOAD_FIELDS = frozenset(
    {"manifest", "change_kind", "design_object", "acl_partition"}
)
_DESIGN_OBJECT_FIELDS = frozenset(
    {
        "design_domain",
        "object_kind",
        "object_level",
        "standalone_value",
        "parent_object_key",
        "design_object_key",
        "canonical_name",
        "governed_scope_type",
        "governed_scope_id",
        "governed_scope_ref",
        "scope_acl_version",
        "scope_lifecycle_epoch",
        "binding_evidence_hashes",
    }
)
_DESIGN_MANIFEST_FIELDS = frozenset(
    {
        "manifest_kind",
        "identity_kind",
        "route_scope",
        "resource_type",
        "resource_ref",
        "owner_user_id",
        "title",
        "description",
        "summary",
        "tags",
        "intents",
        "governed_scope_type",
        "governed_scope_id",
        "governed_scope_ref",
        "scope_acl_version",
        "scope_lifecycle_epoch",
        "design_domain",
        "object_kind",
        "object_level",
        "standalone_value",
        "parent_object_key",
        "design_object_key",
        "canonical_name",
        "object_aliases",
        "binding_evidence_hashes",
        "source_workspace_ids",
        "source_refs",
        "source_episode_refs",
        "artifact_refs",
        "artifact_members",
        "module_terms",
        "evolution_excerpt",
        "revision_ref",
        "allowed_load_modes",
        "discover_principals",
        "read_principals",
    }
)
_DESIGN_REVISION_REF_FIELDS = frozenset(
    {"local_revision", "local_content_hash"}
)
_DESIGN_ARTIFACT_MEMBER_FIELDS = frozenset(
    {
        "artifact_ref",
        "full_version_digest",
        "governed_scope_ref",
        "binding_display",
        "title",
        "document_role",
        "module_terms",
    }
)
_DESIGN_ARTIFACT_REF_FIELDS = frozenset(
    {"identity_kind", "artifact_id", "artifact_view_id"}
)
_DESIGN_FORBIDDEN_FIELDS = frozenset(
    {
        "raw_chat",
        "prompt",
        "response",
        "reasoning",
        "transcript",
        "transcript_ref",
        "source_ref_id",
        "locator",
        "absolute_path",
        "local_absolute_path",
        "patch",
    }
)


class DesignGeneratedRouteStrategy:
    """Design semantics injected into the public Generated Proposal Engine.

    The strategy selects only candidates already isolated to the Proposal ACL
    partition.  It returns a decision; it never writes revisions, heads,
    Manifests, receipts, or search generations itself.
    """

    route_scope = "design_thinking"
    supported_resource_types = frozenset({"design_evolution"})

    def __init__(
        self,
        decider: DesignCanonicalDecider | None = None,
        *,
        max_candidates: int = 8,
        artifact_member_resolver: DesignArtifactMemberResolver | None = None,
    ) -> None:
        self.decider = decider
        self.max_candidates = max(1, min(int(max_candidates), 20))
        self.artifact_member_resolver = artifact_member_resolver

    def validate_proposal(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> None:
        _validate_design_proposal_shape(proposal)
        if proposal.get("route_scope") != self.route_scope:
            raise GeneratedAssetValidationError("design_proposal_route_scope_invalid")
        if proposal.get("resource_type") not in self.supported_resource_types:
            raise GeneratedAssetValidationError("design_proposal_resource_type_invalid")
        route_payload = dict(proposal["route_payload"])
        design_object = dict(route_payload["design_object"])
        if design_object.get("design_domain") not in {"product", "technology", "art"}:
            raise GeneratedAssetValidationError("design_proposal_domain_invalid")
        if design_object.get("governed_scope_type") not in {
            "project",
            "owner_private_professional",
        }:
            raise GeneratedAssetValidationError(
                "design_proposal_scope_type_invalid"
            )
        if not design_object.get("design_object_key") or not design_object.get("canonical_name"):
            raise GeneratedAssetValidationError("design_proposal_object_identity_required")
        if not design_object.get("governed_scope_id") or not design_object.get("binding_evidence_hashes"):
            raise GeneratedAssetValidationError("design_proposal_bound_scope_required")
        manifest = dict(route_payload["manifest"])
        if manifest.get("manifest_kind") != "generated_route_asset":
            raise GeneratedAssetValidationError("design_generated_manifest_kind_invalid")
        if manifest.get("identity_kind") != "local_generated_asset":
            raise GeneratedAssetValidationError("design_generated_identity_kind_invalid")
        if (
            manifest.get("route_scope") != self.route_scope
            or manifest.get("resource_type") != "design_evolution"
            or manifest.get("resource_ref") != proposal.get("local_resource_id")
            or manifest.get("owner_user_id") != principal.user_id
        ):
            raise GeneratedAssetValidationError(
                "design_generated_manifest_identity_invalid"
            )
        revision_ref = dict(manifest["revision_ref"])
        if (
            int(revision_ref.get("local_revision", 0) or 0)
            != int(proposal.get("local_revision", 0) or 0)
            or revision_ref.get("local_content_hash")
            != proposal.get("local_content_hash")
        ):
            raise GeneratedAssetValidationError(
                "design_generated_revision_ref_mismatch"
            )
        for field in (
            "design_domain",
            "object_kind",
            "object_level",
            "standalone_value",
            "parent_object_key",
            "design_object_key",
            "canonical_name",
            "governed_scope_type",
            "governed_scope_id",
            "governed_scope_ref",
            "scope_acl_version",
            "scope_lifecycle_epoch",
            "binding_evidence_hashes",
        ):
            if manifest.get(field) != design_object.get(field):
                raise GeneratedAssetValidationError(
                    f"design_generated_manifest_object_mismatch:{field}"
                )
        if (
            proposal.get("governed_scope_ref")
            != design_object.get("governed_scope_ref")
            or int(proposal.get("expected_acl_version", 0) or 0)
            != int(design_object.get("scope_acl_version", 0) or 0)
            or int(
                proposal.get("observed_scope_lifecycle_epoch", 0) or 0
            )
            != int(design_object.get("scope_lifecycle_epoch", 0) or 0)
        ):
            raise GeneratedAssetValidationError(
                "design_proposal_scope_attestation_mismatch"
            )
        change_kind = str(route_payload.get("change_kind", ""))
        if change_kind == "artifact_identity_rebind" and (
            not proposal.get("canonical_resource_id")
            or int(proposal.get("base_canonical_revision", 0) or 0) < 1
            or not manifest.get("artifact_refs")
        ):
            raise GeneratedAssetValidationError(
                "design_artifact_identity_rebind_contract_invalid"
            )
        if proposal.get("owner_user_id") != principal.user_id:
            raise GeneratedAssetValidationError("design_proposal_owner_mismatch")

    def partition_key(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> str:
        explicit = proposal.get("acl_partition") or dict(proposal.get("route_payload", {})).get("acl_partition")
        if isinstance(explicit, dict):
            return json.dumps(explicit, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        manifest = dict(dict(proposal.get("route_payload", {})).get("manifest", {}))
        shared = any(
            not str(item).startswith(f"user:{principal.user_id}")
            for item in manifest.get("discover_principals", [])
        )
        return (
            f"project:{proposal.get('governed_scope_ref', '')}"
            if shared
            else f"owner:{principal.user_id}"
        )

    def candidate_ids(
        self,
        repository: CentralGeneratedAssetRepository,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> list[str]:
        design_object = dict(dict(proposal.get("route_payload", {})).get("design_object", {}))
        object_key = str(design_object.get("design_object_key", ""))
        domain = str(design_object.get("design_domain", ""))
        scope_id = str(design_object.get("governed_scope_id", ""))
        candidates = repository.candidate_manifests(principal, proposal)
        candidates.sort(
            key=lambda item: (
                str(item.get("design_object_key", "")) == object_key,
                str(item.get("design_domain", "")) == domain,
                str(item.get("governed_scope_id", "")) == scope_id,
                int(item.get("latest_canonical_revision", 0) or 0),
            ),
            reverse=True,
        )
        return [
            str(item["canonical_resource_id"])
            for item in candidates[: self.max_candidates]
        ]

    def decide(
        self,
        proposal: Mapping[str, Any],
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
        principal: AuthenticatedPrincipal,
    ) -> GeneratedRouteDecision:
        if self.decider is None:
            raise GeneratedAssetValidationError(
                "design_canonical_decider_required"
            )
        proposal_for_decider = dict(proposal)
        proposal_manifest = dict(
            dict(proposal_for_decider.get("route_payload", {})).get(
                "manifest", {}
            )
        )
        if (
            proposal_manifest.get("artifact_members")
            and self.artifact_member_resolver is None
        ):
            raise GeneratedAssetValidationError(
                "design_artifact_member_resolver_required"
            )
        if self.artifact_member_resolver is not None:
            route_payload = dict(proposal_for_decider.get("route_payload", {}))
            manifest = dict(route_payload.get("manifest", {}))
            manifest["artifact_members"] = self.artifact_member_resolver(
                proposal,
                principal,
            )
            route_payload["manifest"] = manifest
            proposal_for_decider["route_payload"] = route_payload
        raw = self.decider({
            "proposal": proposal_for_decider,
            "current": dict(current) if current else None,
            "candidates": [dict(item) for item in candidates],
            "principal": {
                "user_id": principal.user_id,
                "endpoint_id": principal.endpoint_id,
                "team_id": principal.team_id,
            },
        })
        decision = (
            raw
            if isinstance(raw, GeneratedRouteDecision)
            else GeneratedRouteDecision(**dict(raw))
        )
        return self._validated_decision(
            decision,
            proposal,
            current,
            candidates,
        )

    def finalize_commit(
        self,
        proposal: Mapping[str, Any],
        receipt: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> None:
        del proposal, receipt, principal

    def _validated_decision(
        self,
        decision: GeneratedRouteDecision,
        proposal: Mapping[str, Any],
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
    ) -> GeneratedRouteDecision:
        if decision.route_decision_code not in {
            "new",
            "evolve",
            "duplicate",
            "conflict",
            "supersede",
        }:
            raise GeneratedAssetValidationError("design_route_decision_invalid")
        if decision.engine_action not in {"create_revision", "bind_existing", "noop", "no_commit"}:
            raise GeneratedAssetValidationError("design_engine_action_invalid")
        allowed_candidate_ids = {
            str(item.get("canonical_resource_id", ""))
            for item in ([current] if current is not None else []) + candidates
            if item.get("canonical_resource_id")
        }
        target_id = str(decision.canonical_resource_id or "")
        if decision.route_decision_code in {"new", "conflict"}:
            if (
                target_id
                or decision.actual_candidate_id
                or decision.observed_target_revision != 0
                or decision.observed_target_content_hash
            ):
                raise GeneratedAssetValidationError(
                    "design_route_target_forbidden"
                )
        elif not target_id or target_id not in allowed_candidate_ids:
            raise GeneratedAssetValidationError(
                "design_route_target_not_in_candidates"
            )
        elif (
            decision.actual_candidate_id != target_id
            or isinstance(decision.observed_target_revision, bool)
            or not isinstance(decision.observed_target_revision, int)
            or decision.observed_target_revision < 1
            or _SHA256.fullmatch(
                str(decision.observed_target_content_hash)
            )
            is None
        ):
            raise GeneratedAssetValidationError(
                "design_route_observed_target_ref_required"
            )
        expected_actions = {
            "new": {"create_revision"},
            "evolve": {"create_revision"},
            "supersede": {"create_revision"},
            "duplicate": {"bind_existing", "noop"},
            "conflict": {"no_commit"},
        }
        if decision.engine_action not in expected_actions[
            decision.route_decision_code
        ]:
            raise GeneratedAssetValidationError(
                "design_route_decision_action_mismatch"
            )
        if decision.engine_action == "create_revision" and not decision.content:
            decision.content = str(proposal.get("proposed_content_body", ""))
        if decision.stale_base_action not in {"conflict", "rebase", "review"}:
            raise GeneratedAssetValidationError("design_stale_base_action_invalid")
        if (
            current
            and proposal["route_payload"].get("change_kind") == "artifact_identity_rebind"
            and decision.route_decision_code == "evolve"
            and target_id == current.get("canonical_resource_id")
            and decision.observed_target_revision == current.get("latest_canonical_revision")
            and sha256_text(decision.content) == decision.observed_target_content_hash
            and decision.manifest.get("artifact_members", []) == current.get("artifact_members", [])
        ):
            decision.engine_action = "noop"
        return decision


def _validate_design_proposal_shape(proposal: Mapping[str, Any]) -> None:
    if not isinstance(proposal, Mapping):
        raise GeneratedAssetValidationError("design_proposal_object_required")
    _require_closed(proposal, _DESIGN_PROPOSAL_FIELDS, "proposal")
    _assert_no_forbidden_fields(proposal)
    try:
        serialized = json.dumps(
            proposal,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise GeneratedAssetValidationError(
            "design_proposal_json_invalid"
        ) from exc
    if len(serialized) > DESIGN_PROPOSAL_MAX_BYTES:
        raise GeneratedAssetValidationError("design_proposal_size_exceeded")
    content = proposal.get("proposed_content_body")
    if not isinstance(content, str):
        raise GeneratedAssetValidationError(
            "design_proposal_content_string_required"
        )
    if len(content.encode("utf-8")) > DESIGN_CONTENT_MAX_BYTES:
        raise GeneratedAssetValidationError("design_proposal_content_size_exceeded")
    _validate_design_bounds(proposal, "proposal", depth=0)

    for field in (
        "proposal_id",
        "proposal_payload_hash",
        "route_scope",
        "resource_type",
        "owner_user_id",
        "origin_endpoint_id",
        "local_resource_id",
        "local_content_hash",
        "canonical_resource_id",
        "base_canonical_content_hash",
        "governed_scope_ref",
        "proposed_content_body",
        "governance_run_id",
        "submitted_at",
    ):
        if field in proposal:
            _require_string(proposal, field, "proposal")
    for field in (
        "local_revision",
        "base_canonical_revision",
        "expected_acl_version",
        "observed_scope_lifecycle_epoch",
    ):
        if field in proposal:
            _require_integer(proposal, field, "proposal")
    for field in ("proposal_payload_hash", "local_content_hash"):
        if not _SHA256.fullmatch(str(proposal.get(field, ""))):
            raise GeneratedAssetValidationError(
                f"design_proposal_digest_invalid:{field}"
            )
    base_hash = str(proposal.get("base_canonical_content_hash", ""))
    if base_hash and not _SHA256.fullmatch(base_hash):
        raise GeneratedAssetValidationError(
            "design_proposal_digest_invalid:base_canonical_content_hash"
        )
    _require_string_list(
        proposal.get("source_fingerprints"), "proposal.source_fingerprints"
    )
    if any(
        not _SHA256.fullmatch(item)
        for item in proposal.get("source_fingerprints", [])
    ):
        raise GeneratedAssetValidationError(
            "design_proposal_source_fingerprint_invalid"
        )

    route_payload = _require_mapping(
        proposal.get("route_payload"), "proposal.route_payload"
    )
    _require_closed(
        route_payload, _DESIGN_ROUTE_PAYLOAD_FIELDS, "proposal.route_payload"
    )
    if route_payload.get("change_kind") not in {
        "create",
        "extend",
        "artifact_identity_rebind",
    }:
        raise GeneratedAssetValidationError(
            "design_proposal_change_kind_invalid"
        )

    design_object = _require_mapping(
        route_payload.get("design_object"),
        "proposal.route_payload.design_object",
    )
    _require_closed(
        design_object,
        _DESIGN_OBJECT_FIELDS,
        "proposal.route_payload.design_object",
    )
    for field in _DESIGN_OBJECT_FIELDS - {
        "scope_acl_version",
        "scope_lifecycle_epoch",
        "binding_evidence_hashes",
    }:
        _require_string(
            design_object, field, "proposal.route_payload.design_object"
        )
    for field in ("scope_acl_version", "scope_lifecycle_epoch"):
        _require_integer(
            design_object, field, "proposal.route_payload.design_object"
        )
    _require_string_list(
        design_object.get("binding_evidence_hashes"),
        "proposal.route_payload.design_object.binding_evidence_hashes",
    )
    if any(
        not _SHA256.fullmatch(item)
        for item in design_object.get("binding_evidence_hashes", [])
    ):
        raise GeneratedAssetValidationError(
            "design_proposal_binding_evidence_hash_invalid"
        )

    manifest = _require_mapping(
        route_payload.get("manifest"), "proposal.route_payload.manifest"
    )
    _require_closed(
        manifest, _DESIGN_MANIFEST_FIELDS, "proposal.route_payload.manifest"
    )
    for field in _DESIGN_MANIFEST_FIELDS - {
        "scope_acl_version",
        "scope_lifecycle_epoch",
        "tags",
        "intents",
        "object_aliases",
        "binding_evidence_hashes",
        "source_workspace_ids",
        "source_refs",
        "source_episode_refs",
        "artifact_refs",
        "artifact_members",
        "module_terms",
        "revision_ref",
        "allowed_load_modes",
        "discover_principals",
        "read_principals",
    }:
        _require_string(manifest, field, "proposal.route_payload.manifest")
    for field in ("scope_acl_version", "scope_lifecycle_epoch"):
        _require_integer(manifest, field, "proposal.route_payload.manifest")
    for field in (
        "tags",
        "intents",
        "object_aliases",
        "binding_evidence_hashes",
        "source_workspace_ids",
        "source_refs",
        "source_episode_refs",
        "artifact_refs",
        "module_terms",
        "allowed_load_modes",
        "discover_principals",
        "read_principals",
    ):
        _require_string_list(
            manifest.get(field), f"proposal.route_payload.manifest.{field}"
        )
    if set(manifest.get("allowed_load_modes", [])) - {
        "summary",
        "search",
        "line_range",
        "full_text",
    }:
        raise GeneratedAssetValidationError(
            "design_proposal_load_mode_invalid"
        )
    if any(
        not _SHA256.fullmatch(item)
        for item in manifest.get("binding_evidence_hashes", [])
    ):
        raise GeneratedAssetValidationError(
            "design_proposal_manifest_digest_invalid:binding_evidence_hashes"
        )
    for ref in manifest.get("artifact_refs", []):
        if _looks_like_absolute_path(ref):
            raise GeneratedAssetValidationError(
                "design_proposal_absolute_artifact_ref_forbidden"
            )

    revision_ref = _require_mapping(
        manifest.get("revision_ref"),
        "proposal.route_payload.manifest.revision_ref",
    )
    _require_closed(
        revision_ref,
        _DESIGN_REVISION_REF_FIELDS,
        "proposal.route_payload.manifest.revision_ref",
    )
    _require_integer(
        revision_ref,
        "local_revision",
        "proposal.route_payload.manifest.revision_ref",
    )
    _require_string(
        revision_ref,
        "local_content_hash",
        "proposal.route_payload.manifest.revision_ref",
    )
    if not _SHA256.fullmatch(str(revision_ref["local_content_hash"])):
        raise GeneratedAssetValidationError(
            "design_proposal_revision_hash_invalid"
        )

    members = manifest.get("artifact_members")
    if not isinstance(members, list) or len(members) > 50:
        raise GeneratedAssetValidationError(
            "design_proposal_artifact_members_invalid"
        )
    for item in members:
        member = _require_mapping(
            item, "proposal.route_payload.manifest.artifact_members[]"
        )
        _require_closed(
            member,
            _DESIGN_ARTIFACT_MEMBER_FIELDS,
            "proposal.route_payload.manifest.artifact_members[]",
        )
        for field in _DESIGN_ARTIFACT_MEMBER_FIELDS - {
            "artifact_ref",
            "module_terms",
        }:
            _require_string(
                member,
                field,
                "proposal.route_payload.manifest.artifact_members[]",
            )
        _require_string_list(
            member.get("module_terms"),
            "proposal.route_payload.manifest.artifact_members[].module_terms",
        )
        artifact_ref = _require_mapping(
            member.get("artifact_ref"),
            "proposal.route_payload.manifest.artifact_members[].artifact_ref",
        )
        _require_closed(
            artifact_ref,
            _DESIGN_ARTIFACT_REF_FIELDS,
            "proposal.route_payload.manifest.artifact_members[].artifact_ref",
        )
        for field in _DESIGN_ARTIFACT_REF_FIELDS:
            _require_string(
                artifact_ref,
                field,
                "proposal.route_payload.manifest.artifact_members[].artifact_ref",
            )
        if artifact_ref.get("identity_kind") != "local_artifact":
            raise GeneratedAssetValidationError(
                "design_proposal_member_local_artifact_ref_required"
            )
        artifact_id = str(artifact_ref.get("artifact_id", ""))
        artifact_view_id = str(artifact_ref.get("artifact_view_id", ""))
        governed_scope_ref = str(member.get("governed_scope_ref", ""))
        expected_view_id = "aview_" + sha256_text(
            f"{artifact_id}:design_thinking:{governed_scope_ref}"
        ).removeprefix("sha256:")[:32]
        if (
            not artifact_id.startswith("lart_")
            or artifact_view_id != expected_view_id
            or governed_scope_ref != str(manifest["governed_scope_ref"])
        ):
            raise GeneratedAssetValidationError(
                "design_proposal_member_exact_governed_view_required"
            )
        if safe_design_member_binding_display(
            member["binding_display"]
        ) != str(member["binding_display"]):
            raise GeneratedAssetValidationError(
                "design_proposal_unsafe_member_display_forbidden"
            )
        digest = str(member["full_version_digest"])
        if not _SHA256.fullmatch(digest):
            raise GeneratedAssetValidationError(
                "design_proposal_member_digest_invalid"
            )

    for raw_partition in (
        proposal.get("acl_partition"),
        route_payload.get("acl_partition"),
    ):
        if raw_partition is not None:
            _validate_acl_partition(raw_partition)


def _validate_acl_partition(value: Any) -> None:
    partition = _require_mapping(value, "proposal.acl_partition")
    kind = partition.get("kind")
    if kind == "owner_private":
        allowed = frozenset({"kind", "owner_user_id"})
    elif kind == "project":
        allowed = frozenset(
            {
                "kind",
                "scope_ref",
                "acl_version",
                "lifecycle_epoch",
                "access_principals",
            }
        )
    else:
        raise GeneratedAssetValidationError(
            "design_proposal_acl_partition_invalid"
        )
    _require_closed(partition, allowed, "proposal.acl_partition")
    _require_string(partition, "kind", "proposal.acl_partition")
    if kind == "owner_private":
        _require_string(partition, "owner_user_id", "proposal.acl_partition")
    else:
        _require_string(partition, "scope_ref", "proposal.acl_partition")
        _require_integer(partition, "acl_version", "proposal.acl_partition")
        _require_integer(
            partition, "lifecycle_epoch", "proposal.acl_partition"
        )
        _require_string_list(
            partition.get("access_principals"),
            "proposal.acl_partition.access_principals",
        )


def _require_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise GeneratedAssetValidationError(
            f"design_proposal_object_required:{path}"
        )
    return value


def _require_closed(
    value: Mapping[str, Any], allowed: frozenset[str] | set[str], path: str
) -> None:
    unknown = sorted(str(key) for key in value if str(key) not in allowed)
    if unknown:
        raise GeneratedAssetValidationError(
            f"design_proposal_unknown_field:{path}.{unknown[0]}"
        )


def _require_string(
    value: Mapping[str, Any], field: str, path: str
) -> None:
    if field not in value or not isinstance(value[field], str):
        raise GeneratedAssetValidationError(
            f"design_proposal_string_required:{path}.{field}"
        )


def _require_integer(
    value: Mapping[str, Any], field: str, path: str
) -> None:
    if (
        field not in value
        or not isinstance(value[field], int)
        or isinstance(value[field], bool)
    ):
        raise GeneratedAssetValidationError(
            f"design_proposal_integer_required:{path}.{field}"
        )


def _require_string_list(value: Any, path: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise GeneratedAssetValidationError(
            f"design_proposal_string_array_required:{path}"
        )
    if len(value) > DESIGN_MAX_ARRAY_ITEMS:
        raise GeneratedAssetValidationError(
            f"design_proposal_array_size_exceeded:{path}"
        )


def _assert_no_forbidden_fields(
    value: Any, path: tuple[str, ...] = ()
) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if str(key).casefold() in _DESIGN_FORBIDDEN_FIELDS:
                raise GeneratedAssetValidationError(
                    "design_proposal_forbidden_field:"
                    + ".".join((*path, str(key)))
                )
            _assert_no_forbidden_fields(item, (*path, str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_no_forbidden_fields(item, (*path, str(index)))


def _validate_design_bounds(value: Any, path: str, *, depth: int) -> None:
    if depth > DESIGN_MAX_DEPTH:
        raise GeneratedAssetValidationError("design_proposal_depth_exceeded")
    if isinstance(value, Mapping):
        if len(value) > 64:
            raise GeneratedAssetValidationError(
                f"design_proposal_object_size_exceeded:{path}"
            )
        for key, item in value.items():
            _validate_design_bounds(
                item, f"{path}.{key}", depth=depth + 1
            )
        return
    if isinstance(value, list):
        if len(value) > DESIGN_MAX_ARRAY_ITEMS:
            raise GeneratedAssetValidationError(
                f"design_proposal_array_size_exceeded:{path}"
            )
        for index, item in enumerate(value):
            _validate_design_bounds(
                item, f"{path}[{index}]", depth=depth + 1
            )
        return
    if (
        isinstance(value, str)
        and path != "proposal.proposed_content_body"
        and len(value.encode("utf-8")) > DESIGN_FIELD_MAX_BYTES
    ):
        raise GeneratedAssetValidationError(
            f"design_proposal_string_size_exceeded:{path}"
        )
    if value is not None and not isinstance(value, (str, int, float, bool)):
        raise GeneratedAssetValidationError(
            f"design_proposal_scalar_type_invalid:{path}"
        )


def _looks_like_absolute_path(value: str) -> bool:
    stripped = value.strip()
    return bool(
        stripped.startswith(("/", "\\"))
        or re.match(r"^[A-Za-z]:[\\/]", stripped)
    )


__all__ = ["DesignCanonicalDecider", "DesignGeneratedRouteStrategy"]
