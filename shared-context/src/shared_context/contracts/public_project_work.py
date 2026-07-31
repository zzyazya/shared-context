from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Mapping, Sequence

from .utils import sha256_text, utf8_safe_json_value


PUBLIC_PROJECT_WORK_ROUTE_SCOPE = "public_project_work_progress"
PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA = "public_project_work_observation.v1"
PUBLIC_PROJECT_WORK_CATALOG_TRANSACTION_SCHEMA = (
    "public_project_work_catalog_transaction.v1"
)
PUBLIC_PROJECT_WORK_CONTRIBUTION_COMMAND_SCHEMA = (
    "public_project_work_contribution_command.v1"
)
PUBLIC_PROJECT_WORK_VERIFICATION_COMMAND_SCHEMA = (
    "public_project_work_verification_command.v1"
)
PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA = (
    "public_project_work_participation_command.v1"
)
PUBLIC_PROJECT_WORK_APPLICATION_RECEIPT_SCHEMA = (
    "public_project_work_application_receipt.v1"
)
PUBLIC_PROJECT_WORK_PARTICIPATION_PREVIEW_SELECTOR_VERSION = (
    "public_project_work_participation_preview.v1"
)
PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA = (
    "public_project_work_catalog_proposal.v1"
)
PUBLIC_PROJECT_WORK_SELECTOR_VERSION = "public_project_work_selector.v1"
PUBLIC_PROJECT_WORK_QUERY_CURSOR_SCHEMA = "public_project_work_query_cursor.v1"
PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION = (
    "public_project_work_target_selector.v1"
)
PUBLIC_PROJECT_WORK_QUERY_FILTER_FIELDS = frozenset(
    {
        "workstream_id",
        "milestone_id",
        "feature_id",
        "work_package_id",
        "owner_user_id",
        "role",
        "status",
        "business_lifecycle",
        "freshness",
        "dependency_id",
    }
)
PUBLIC_PROJECT_WORK_QUERY_ROLES = frozenset(
    {
        "primary_owner",
        "participant",
        "contributor",
        "reviewer",
        "tester",
        "acceptance_owner",
        "coordinator",
        "maintainer",
    }
)
PUBLIC_PROJECT_WORK_QUERY_STATUSES = frozenset(
    {
        "current",
        "not_started",
        "in_progress",
        "blocked",
        "ready_for_verification",
        "verification_failed",
        "done",
    }
)

PUBLIC_PROJECT_WORK_ACTIONS = frozenset(
    {
        "read_project_work",
        "manage_project_work_catalog",
        "contribute_project_work",
        "verify_project_work",
        "manage_progress_participation",
    }
)
OBSERVATION_KINDS = frozenset(
    {
        "work_package_contribution",
        "verification_attestation",
    }
)
PARTICIPATION_MODES = frozenset(
    {"disabled", "explicit_only", "background_contribution"}
)
ATTENTION_MODES = frozenset({"contribute", "verify"})
CATALOG_BUSINESS_LIFECYCLES = frozenset(
    {"planned", "active", "paused", "cancelled", "superseded", "archived"}
)
DELIVERY_SUBJECT_KINDS = frozenset(
    {
        "commit",
        "build",
        "artifact",
        "deployment",
        "document",
        "acceptance_subject",
    }
)
VERIFICATION_KINDS = frozenset(
    {"automated_test", "manual_test", "integration_test", "acceptance"}
)
VERIFICATION_RESULTS = frozenset({"passed", "failed"})
CONTRIBUTOR_ROLES = frozenset(
    {
        "primary_owner",
        "contributor",
        "reviewer",
        "tester",
        "acceptance_owner",
        "coordinator",
        "maintainer",
    }
)

MAX_PUBLIC_PROJECT_WORK_PAYLOAD_BYTES = 256_000
MAX_PUBLIC_PROJECT_WORK_TEXT_BYTES = 24_000
MAX_PUBLIC_PROJECT_WORK_ARRAY_ITEMS = 100
MAX_PUBLIC_PROJECT_WORK_DEPTH = 8
MAX_PUBLIC_PROJECT_WORK_PROJECT_ID_BYTES = 192
MAX_PUBLIC_PROJECT_WORK_CATALOG_CHANGES = 100

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,191}$")
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_TRANSPORT_IDENTITY_FIELDS = frozenset(
    {
        "actor",
        "actor_user_id",
        "authenticated_principal",
        "identity",
        "origin_endpoint_id",
        "principal_endpoint_id",
        "principal_user_id",
        "requester",
        "requester_user_id",
        "team_id",
    }
)
_FORBIDDEN_CONTENT_FIELDS = frozenset(
    {
        "absolute_path",
        "chain_of_thought",
        "command_output",
        "diff",
        "full_chat",
        "full_document",
        "full_log",
        "local_absolute_path",
        "locator",
        "patch_text",
        "prompt",
        "raw_chat",
        "raw_prompt",
        "raw_response",
        "reasoning",
        "response",
        "test_log",
        "transcript",
        "transcript_ref",
    }
)
_EVIDENCE_FIELDS = frozenset(
    {"evidence_ref", "evidence_kind", "digest", "observed_at", "coverage"}
)
_SOURCE_FIELDS = frozenset(
    {
        "source_kind",
        "source_id",
        "source_revision",
        "source_hash",
        "occurred_at",
        "risk_flags",
    }
)
_TARGET_SELECTOR_FIELDS = frozenset(
    {
        "selector_version",
        "project_id",
        "governed_scope_ref",
        "acl_version",
        "lifecycle_epoch",
        "catalog_revision",
        "feature_id",
        "work_package_id",
    }
)
_PUBLIC_SELECTOR_FIELDS = frozenset(
    {
        "selector_version",
        "object_kind",
        "project_id",
        "governed_scope_ref",
        "acl_version",
        "lifecycle_epoch",
        "catalog_revision",
        "feature_id",
        "work_package_id",
        "note_canonical_resource_id",
        "note_revision",
        "note_content_hash",
        "feature_progress_revision",
        "input_note_revision_set_digest",
        "object_read_digest",
        "query_view_generation",
    }
)


class PublicProjectWorkContractError(ValueError):
    pass


def validate_public_project_work_project_id(value: Any) -> str:
    if not isinstance(value, str):
        raise PublicProjectWorkContractError(
            "public_project_work_project_id_invalid"
        )
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PublicProjectWorkContractError(
            "public_project_work_project_id_invalid"
        ) from exc
    if (
        not value
        or value != value.strip()
        or not value.isprintable()
        or len(encoded) > MAX_PUBLIC_PROJECT_WORK_PROJECT_ID_BYTES
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_project_id_invalid"
        )
    return value


def validate_public_project_work_filters(
    value: Mapping[str, Any] | None,
) -> dict[str, str]:
    if value is None:
        return {}
    filters = _mapping(value, "public_project_work_filters")
    unknown = sorted(
        set(filters).difference(PUBLIC_PROJECT_WORK_QUERY_FILTER_FIELDS)
    )
    if unknown:
        raise PublicProjectWorkContractError(
            "public_project_work_filters_unknown_fields:"
            + ",".join(unknown)
        )
    result: dict[str, str] = {}
    for field, raw in filters.items():
        text = _nonempty_text(raw, field, maximum=192)
        if field in {
            "workstream_id",
            "milestone_id",
            "feature_id",
            "work_package_id",
            "owner_user_id",
            "dependency_id",
        }:
            _safe_id(text, field)
        result[field] = text
    role = result.get("role", "")
    if role and role not in PUBLIC_PROJECT_WORK_QUERY_ROLES:
        raise PublicProjectWorkContractError(
            "public_project_work_filter_role_invalid"
        )
    status = result.get("status", "")
    if status and status not in PUBLIC_PROJECT_WORK_QUERY_STATUSES:
        raise PublicProjectWorkContractError(
            "public_project_work_filter_status_invalid"
        )
    lifecycle = result.get("business_lifecycle", "")
    if lifecycle and lifecycle not in CATALOG_BUSINESS_LIFECYCLES:
        raise PublicProjectWorkContractError(
            "public_project_work_filter_lifecycle_invalid"
        )
    freshness = result.get("freshness", "")
    if freshness and freshness not in {"fresh", "pending_merge"}:
        raise PublicProjectWorkContractError(
            "public_project_work_filter_freshness_invalid"
        )
    return result


def validate_public_project_work_query_cursor(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    cursor = _mapping(value, "public_project_work_query_cursor")
    _require_exact_fields(
        cursor,
        {
            "schema",
            "query_digest",
            "query_view_generation",
            "next_offset",
            "page_size",
            "seal",
        },
        "public_project_work_query_cursor",
    )
    if cursor["schema"] != PUBLIC_PROJECT_WORK_QUERY_CURSOR_SCHEMA:
        raise PublicProjectWorkContractError(
            "public_project_work_query_cursor_schema_invalid"
        )
    page_size = _positive_int(cursor, "page_size")
    if page_size > 50:
        raise PublicProjectWorkContractError(
            "public_project_work_query_cursor_page_size_range_invalid"
        )
    return {
        "schema": PUBLIC_PROJECT_WORK_QUERY_CURSOR_SCHEMA,
        "query_digest": _digest(cursor["query_digest"], "query_digest"),
        "query_view_generation": _positive_int(
            cursor, "query_view_generation"
        ),
        "next_offset": _positive_int(cursor, "next_offset"),
        "page_size": page_size,
        "seal": _digest(cursor["seal"], "seal"),
    }


def public_project_work_payload_hash(
    value: Mapping[str, Any],
    *,
    exclude: Sequence[str] = ("payload_hash",),
) -> str:
    excluded = {str(item) for item in exclude}
    material = {
        str(key): utf8_safe_json_value(item)
        for key, item in value.items()
        if str(key) not in excluded
    }
    return sha256_text(
        json.dumps(
            material,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def validate_public_project_work_catalog_transaction(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    transaction = _mapping(value, "catalog_transaction")
    _validate_json_bounds(transaction, "catalog_transaction")
    _assert_no_forbidden_fields(transaction)
    expected = {
        "transaction_schema",
        "command_id",
        "payload_hash",
        "project_id",
        "governed_scope_ref",
        "expected_acl_version",
        "observed_scope_lifecycle_epoch",
        "expected_catalog_revision",
        "changes",
        "proposal_acceptance_ids",
        "proposal_rejections",
        "dry_run",
    }
    _require_exact_fields(
        transaction, expected, "public_project_work_catalog_transaction"
    )
    if (
        transaction["transaction_schema"]
        != PUBLIC_PROJECT_WORK_CATALOG_TRANSACTION_SCHEMA
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_transaction_schema_invalid"
        )
    command_id = _string(transaction, "command_id")
    _safe_id(command_id, "command_id")
    project_id = validate_public_project_work_project_id(
        _string(transaction, "project_id")
    )
    scope_ref = _nonempty_string(transaction, "governed_scope_ref")
    if not isinstance(transaction["dry_run"], bool):
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_transaction_dry_run_boolean_required"
        )
    changes_raw = _list(transaction["changes"], "changes")
    if len(changes_raw) > MAX_PUBLIC_PROJECT_WORK_CATALOG_CHANGES:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_transaction_changes_too_many"
        )
    changes: list[dict[str, Any]] = []
    client_refs: set[str] = set()
    for raw in changes_raw:
        change = _mapping(raw, "catalog_transaction_change")
        _require_exact_fields(
            change,
            {"client_ref", "target", "patch"},
            "public_project_work_catalog_transaction_change",
        )
        client_ref = _bounded_text(
            change["client_ref"], "client_ref", maximum=192
        )
        if client_ref:
            _safe_id(client_ref, "client_ref")
            if client_ref in client_refs:
                raise PublicProjectWorkContractError(
                    "public_project_work_catalog_transaction_client_ref_duplicate"
                )
            client_refs.add(client_ref)
        target = validate_catalog_target(change["target"])
        changes.append(
            {
                "client_ref": client_ref,
                "target": target,
                "patch": validate_catalog_patch(
                    change["patch"], target_kind=target["target_kind"]
                ),
            }
        )
    acceptance_ids = _string_list(
        transaction["proposal_acceptance_ids"],
        "proposal_acceptance_ids",
    )
    for proposal_id in acceptance_ids:
        _safe_id(proposal_id, "proposal_acceptance_id")
    proposal_rejections: list[dict[str, str]] = []
    rejection_ids: set[str] = set()
    for raw in _list(transaction["proposal_rejections"], "proposal_rejections"):
        rejection = _mapping(raw, "proposal_rejection")
        _require_exact_fields(
            rejection,
            {"proposal_id", "reason"},
            "public_project_work_proposal_rejection",
        )
        proposal_id = _string(rejection, "proposal_id")
        _safe_id(proposal_id, "proposal_id")
        if proposal_id in rejection_ids:
            raise PublicProjectWorkContractError(
                "public_project_work_proposal_rejection_duplicate"
            )
        rejection_ids.add(proposal_id)
        proposal_rejections.append(
            {
                "proposal_id": proposal_id,
                "reason": _bounded_text(
                    rejection["reason"], "reason", maximum=2_000
                ),
            }
        )
    if set(acceptance_ids).intersection(rejection_ids):
        raise PublicProjectWorkContractError(
            "public_project_work_proposal_decision_conflict"
        )
    if not changes and not acceptance_ids and not proposal_rejections:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_transaction_change_required"
        )
    _validate_payload_hash(transaction)
    return {
        **_json_clone(transaction),
        "command_id": command_id,
        "project_id": project_id,
        "governed_scope_ref": scope_ref,
        "expected_acl_version": _positive_int(
            transaction, "expected_acl_version"
        ),
        "observed_scope_lifecycle_epoch": _positive_int(
            transaction, "observed_scope_lifecycle_epoch"
        ),
        "expected_catalog_revision": _nonnegative_int(
            transaction, "expected_catalog_revision"
        ),
        "changes": changes,
        "proposal_acceptance_ids": sorted(set(acceptance_ids)),
        "proposal_rejections": proposal_rejections,
        "dry_run": bool(transaction["dry_run"]),
    }


def validate_public_project_work_contribution_command(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    command = _mapping(value, "contribution_command")
    _validate_json_bounds(command, "contribution_command")
    _assert_no_forbidden_fields(command)
    expected = {
        "command_schema",
        "command_id",
        "payload_hash",
        "project_id",
        "governed_scope_ref",
        "expected_acl_version",
        "observed_scope_lifecycle_epoch",
        "catalog_revision",
        "target_selector",
        "contributor_role",
        "observed_stage",
        "understanding_delta",
        "approach_delta",
        "execution_plan_delta",
        "progress_delta",
        "blocker_delta",
        "next_action_delta",
        "completion_claim",
        "verification_claim",
        "evidence_refs",
    }
    _require_exact_fields(
        command, expected, "public_project_work_contribution_command"
    )
    if (
        command["command_schema"]
        != PUBLIC_PROJECT_WORK_CONTRIBUTION_COMMAND_SCHEMA
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_contribution_command_schema_invalid"
        )
    command_id = _string(command, "command_id")
    _safe_id(command_id, "command_id")
    project_id = validate_public_project_work_project_id(
        _string(command, "project_id")
    )
    target = validate_public_project_work_target_selector(
        command["target_selector"]
    )
    _require_target_project(target, project_id)
    if not target["work_package_id"]:
        raise PublicProjectWorkContractError(
            "public_project_work_contribution_work_package_required"
        )
    role = _string(command, "contributor_role")
    if role not in CONTRIBUTOR_ROLES:
        raise PublicProjectWorkContractError(
            "public_project_work_contributor_role_invalid"
        )
    result = _json_clone(command)
    for field in (
        "observed_stage",
        "understanding_delta",
        "approach_delta",
        "execution_plan_delta",
        "progress_delta",
        "blocker_delta",
        "next_action_delta",
        "verification_claim",
    ):
        result[field] = _bounded_text(command[field], field)
    if not isinstance(command["completion_claim"], bool):
        raise PublicProjectWorkContractError(
            "public_project_work_completion_claim_boolean_required"
        )
    result["completion_claim"] = bool(command["completion_claim"])
    result["evidence_refs"] = validate_evidence_refs(command["evidence_refs"])
    if role in {"tester", "acceptance_owner"} and (
        not result["verification_claim"].strip()
        or result["observed_stage"].strip()
        or result["completion_claim"]
        or any(
            result[field].strip()
            for field in (
                "understanding_delta",
                "approach_delta",
                "execution_plan_delta",
                "progress_delta",
                "blocker_delta",
                "next_action_delta",
            )
        )
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_verification_only_contribution_required"
        )
    if not (
        result["observed_stage"].strip()
        or result["completion_claim"]
        or result["evidence_refs"]
        or any(
            result[field].strip()
            for field in (
                "understanding_delta",
                "approach_delta",
                "execution_plan_delta",
                "progress_delta",
                "blocker_delta",
                "next_action_delta",
                "verification_claim",
            )
        )
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_contribution_fact_required"
        )
    _validate_payload_hash(command)
    return {
        **result,
        "command_id": command_id,
        "project_id": project_id,
        "governed_scope_ref": _nonempty_string(
            command, "governed_scope_ref"
        ),
        "expected_acl_version": _positive_int(
            command, "expected_acl_version"
        ),
        "observed_scope_lifecycle_epoch": _positive_int(
            command, "observed_scope_lifecycle_epoch"
        ),
        "catalog_revision": _positive_int(command, "catalog_revision"),
        "target_selector": target,
        "contributor_role": role,
    }


def validate_public_project_work_verification_command(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    command = _mapping(value, "verification_command")
    _validate_json_bounds(command, "verification_command")
    _assert_no_forbidden_fields(command)
    expected = {
        "command_schema",
        "command_id",
        "payload_hash",
        "project_id",
        "governed_scope_ref",
        "expected_acl_version",
        "observed_scope_lifecycle_epoch",
        "catalog_revision",
        "expected_verification_revision",
        "target_selector",
        "attestation_action",
        "supersedes_attestation_id",
        "check_results",
        "delivery_subject",
        "result_source_ref",
    }
    _require_exact_fields(
        command, expected, "public_project_work_verification_command"
    )
    if (
        command["command_schema"]
        != PUBLIC_PROJECT_WORK_VERIFICATION_COMMAND_SCHEMA
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_verification_command_schema_invalid"
        )
    command_id = _string(command, "command_id")
    _safe_id(command_id, "command_id")
    project_id = validate_public_project_work_project_id(
        _string(command, "project_id")
    )
    target = validate_public_project_work_target_selector(
        command["target_selector"]
    )
    _require_target_project(target, project_id)
    action = _string(command, "attestation_action")
    if action not in {"attest", "withdraw"}:
        raise PublicProjectWorkContractError(
            "public_project_work_attestation_action_invalid"
        )
    supersedes = _bounded_text(
        command["supersedes_attestation_id"],
        "supersedes_attestation_id",
        maximum=192,
    )
    if action == "withdraw" and not supersedes:
        raise PublicProjectWorkContractError(
            "public_project_work_withdrawal_target_required"
        )
    if supersedes:
        _safe_id(supersedes, "supersedes_attestation_id")
    checks = validate_verification_check_results(
        command["check_results"], allow_empty=action == "withdraw"
    )
    delivery = _mapping(command["delivery_subject"], "delivery_subject")
    _require_exact_fields(
        delivery,
        {
            "subject_kind",
            "subject_id",
            "subject_revision",
            "subject_digest",
            "source_system",
        },
        "public_project_work_delivery_subject_command",
    )
    normalized_delivery = {
        "subject_kind": _bounded_text(
            delivery["subject_kind"], "subject_kind", maximum=128
        ),
        "subject_id": _bounded_text(
            delivery["subject_id"], "subject_id", maximum=512
        ),
        "subject_revision": _bounded_text(
            delivery["subject_revision"], "subject_revision", maximum=512
        ),
        "subject_digest": _digest_or_empty(
            delivery["subject_digest"], "subject_digest"
        ),
        "source_system": _bounded_text(
            delivery["source_system"], "source_system", maximum=128
        ),
    }
    if action == "attest":
        if normalized_delivery["subject_kind"] not in DELIVERY_SUBJECT_KINDS:
            raise PublicProjectWorkContractError(
                "public_project_work_delivery_subject_kind_invalid"
            )
        for field in (
            "subject_id",
            "subject_revision",
            "source_system",
        ):
            if not normalized_delivery[field]:
                raise PublicProjectWorkContractError(
                    f"public_project_work_{field}_required"
                )
            if field == "subject_id" and _looks_like_absolute_path(
                normalized_delivery[field]
            ):
                raise PublicProjectWorkContractError(
                    "public_project_work_subject_id_local_path_forbidden"
                )
    elif any(normalized_delivery.values()):
        raise PublicProjectWorkContractError(
            "public_project_work_withdrawal_delivery_subject_forbidden"
        )
    result_source_ref = _bounded_text(
        command["result_source_ref"], "result_source_ref", maximum=512
    )
    if action == "attest" and (
        not result_source_ref or _looks_like_absolute_path(result_source_ref)
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_result_source_ref_invalid"
        )
    if action == "withdraw" and result_source_ref:
        raise PublicProjectWorkContractError(
            "public_project_work_withdrawal_result_source_forbidden"
        )
    _validate_payload_hash(command)
    return {
        **_json_clone(command),
        "command_id": command_id,
        "project_id": project_id,
        "governed_scope_ref": _nonempty_string(
            command, "governed_scope_ref"
        ),
        "expected_acl_version": _positive_int(
            command, "expected_acl_version"
        ),
        "observed_scope_lifecycle_epoch": _positive_int(
            command, "observed_scope_lifecycle_epoch"
        ),
        "catalog_revision": _positive_int(command, "catalog_revision"),
        "expected_verification_revision": _nonnegative_int(
            command, "expected_verification_revision"
        ),
        "target_selector": target,
        "attestation_action": action,
        "supersedes_attestation_id": supersedes,
        "check_results": checks,
        "delivery_subject": normalized_delivery,
        "result_source_ref": result_source_ref,
    }


def validate_public_project_work_participation_command(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    command = _mapping(value, "participation_command")
    _validate_json_bounds(command, "participation_command")
    _assert_no_forbidden_fields(command)
    expected = {
        "command_schema",
        "command_id",
        "payload_hash",
        "project_id",
        "governed_scope_ref",
        "expected_acl_version",
        "observed_scope_lifecycle_epoch",
        "participation_mode",
        "allowed_attention_modes",
        "expected_grant_revision",
    }
    _require_exact_fields(
        command, expected, "public_project_work_participation_command"
    )
    if (
        command["command_schema"]
        != PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_participation_command_schema_invalid"
        )
    command_id = _string(command, "command_id")
    _safe_id(command_id, "command_id")
    project_id = validate_public_project_work_project_id(
        _string(command, "project_id")
    )
    mode = _string(command, "participation_mode")
    if mode not in PARTICIPATION_MODES:
        raise PublicProjectWorkContractError(
            "public_project_work_participation_mode_invalid"
        )
    attention_modes = _string_list(
        command["allowed_attention_modes"], "allowed_attention_modes"
    )
    if not set(attention_modes).issubset(ATTENTION_MODES):
        raise PublicProjectWorkContractError(
            "public_project_work_attention_mode_invalid"
        )
    if mode != "background_contribution" and attention_modes:
        raise PublicProjectWorkContractError(
            "public_project_work_attention_modes_require_background"
        )
    if mode == "background_contribution" and not attention_modes:
        raise PublicProjectWorkContractError(
            "public_project_work_background_attention_mode_required"
        )
    _validate_payload_hash(command)
    return {
        **_json_clone(command),
        "command_id": command_id,
        "project_id": project_id,
        "governed_scope_ref": _nonempty_string(
            command, "governed_scope_ref"
        ),
        "expected_acl_version": _positive_int(
            command, "expected_acl_version"
        ),
        "observed_scope_lifecycle_epoch": _positive_int(
            command, "observed_scope_lifecycle_epoch"
        ),
        "participation_mode": mode,
        "allowed_attention_modes": sorted(set(attention_modes)),
        "expected_grant_revision": _nonnegative_int(
            command, "expected_grant_revision"
        ),
    }


def validate_public_project_work_observation(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    observation = _mapping(value, "observation")
    _validate_json_bounds(observation, "observation")
    _assert_no_forbidden_fields(observation)
    kind = _string(observation, "observation_kind")
    if kind not in OBSERVATION_KINDS:
        raise PublicProjectWorkContractError(
            "public_project_work_observation_kind_invalid"
        )
    common = {
        "observation_schema",
        "observation_kind",
        "observation_id",
        "payload_hash",
        "project_id",
        "governed_scope_ref",
        "expected_acl_version",
        "observed_scope_lifecycle_epoch",
    }
    branch_fields = {
        "work_package_contribution": {
            "catalog_revision",
            "target_selector",
            "contributor_role",
            "observed_stage",
            "understanding_delta",
            "approach_delta",
            "execution_plan_delta",
            "progress_delta",
            "blocker_delta",
            "next_action_delta",
            "completion_claim",
            "verification_claim",
            "evidence_refs",
            "source",
        },
        "verification_attestation": {
            "catalog_revision",
            "expected_verification_revision",
            "target_selector",
            "attestation_action",
            "supersedes_attestation_id",
            "check_results",
            "delivery_subject_selector",
            "result_source",
            "occurred_at",
        },
    }
    _require_exact_fields(
        observation,
        common | branch_fields[kind],
        "public_project_work_observation",
    )
    if observation["observation_schema"] != PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA:
        raise PublicProjectWorkContractError(
            "public_project_work_observation_schema_invalid"
        )
    _safe_id(_string(observation, "observation_id"), "observation_id")
    validate_public_project_work_project_id(
        _string(observation, "project_id")
    )
    _nonempty_string(observation, "governed_scope_ref")
    _positive_int(observation, "expected_acl_version")
    _positive_int(observation, "observed_scope_lifecycle_epoch")
    _validate_payload_hash(observation)

    result = _json_clone(observation)
    if kind == "work_package_contribution":
        result["catalog_revision"] = _positive_int(
            observation, "catalog_revision"
        )
        result["target_selector"] = validate_public_project_work_target_selector(
            observation["target_selector"]
        )
        _require_target_project(
            result["target_selector"], result["project_id"]
        )
        if not result["target_selector"]["work_package_id"]:
            raise PublicProjectWorkContractError(
                "public_project_work_contribution_work_package_required"
            )
        role = _string(observation, "contributor_role")
        if role not in CONTRIBUTOR_ROLES:
            raise PublicProjectWorkContractError(
                "public_project_work_contributor_role_invalid"
            )
        result["contributor_role"] = role
        result["observed_stage"] = _bounded_text(
            observation.get("observed_stage", ""), "observed_stage"
        )
        for field in (
            "understanding_delta",
            "approach_delta",
            "execution_plan_delta",
            "progress_delta",
            "blocker_delta",
            "next_action_delta",
            "verification_claim",
        ):
            result[field] = _bounded_text(observation[field], field)
        if not isinstance(observation["completion_claim"], bool):
            raise PublicProjectWorkContractError(
                "public_project_work_completion_claim_boolean_required"
            )
        result["completion_claim"] = bool(
            observation["completion_claim"]
        )
        result["evidence_refs"] = validate_evidence_refs(
            observation["evidence_refs"]
        )
        if role in {"tester", "acceptance_owner"} and (
            not str(result["verification_claim"]).strip()
            or str(result["observed_stage"]).strip()
            or result["completion_claim"]
            or any(
                str(result[field]).strip()
                for field in (
                    "understanding_delta",
                    "approach_delta",
                    "execution_plan_delta",
                    "progress_delta",
                    "blocker_delta",
                    "next_action_delta",
                )
            )
        ):
            raise PublicProjectWorkContractError(
                "public_project_work_verification_only_contribution_required"
            )
        if not (
            str(result["observed_stage"]).strip()
            or result["completion_claim"]
            or result["evidence_refs"]
            or any(
                str(result[field]).strip()
                for field in (
                    "understanding_delta",
                    "approach_delta",
                    "execution_plan_delta",
                    "progress_delta",
                    "blocker_delta",
                    "next_action_delta",
                    "verification_claim",
                )
            )
        ):
            raise PublicProjectWorkContractError(
                "public_project_work_contribution_fact_required"
            )
        result["source"] = validate_public_project_work_source(
            observation["source"]
        )
    else:
        result["catalog_revision"] = _positive_int(
            observation, "catalog_revision"
        )
        result["expected_verification_revision"] = _nonnegative_int(
            observation, "expected_verification_revision"
        )
        result["target_selector"] = validate_public_project_work_target_selector(
            observation["target_selector"]
        )
        _require_target_project(
            result["target_selector"], result["project_id"]
        )
        action = _string(observation, "attestation_action")
        if action not in {"attest", "withdraw"}:
            raise PublicProjectWorkContractError(
                "public_project_work_attestation_action_invalid"
            )
        supersedes = _bounded_text(
            observation["supersedes_attestation_id"],
            "supersedes_attestation_id",
            maximum=192,
        )
        if action == "withdraw" and not supersedes:
            raise PublicProjectWorkContractError(
                "public_project_work_withdrawal_target_required"
            )
        if supersedes:
            _safe_id(supersedes, "supersedes_attestation_id")
        result["attestation_action"] = action
        result["supersedes_attestation_id"] = supersedes
        result["check_results"] = validate_verification_check_results(
            observation["check_results"], allow_empty=action == "withdraw"
        )
        result["delivery_subject_selector"] = (
            validate_delivery_subject_selector(
                observation["delivery_subject_selector"]
            )
        )
        result["result_source"] = validate_verification_result_source(
            observation["result_source"]
        )
        result["occurred_at"] = _offset_timestamp(
            observation["occurred_at"], "occurred_at"
        )
    return result


def catalog_proposal_formal_missing_fields(
    *,
    proposal_kind: str,
    target_kind: str,
    change_kind: str,
    set_fields: Mapping[str, Any],
) -> tuple[str, ...]:
    if change_kind != "upsert":
        return ()
    missing: list[str] = []
    if target_kind == "feature":
        if not str(set_fields.get("goal_and_boundary", "")).strip():
            missing.append("goal_and_boundary")
        if not isinstance(set_fields.get("verification_policy"), Mapping):
            missing.append("verification_policy")
        if (
            str(set_fields.get("business_lifecycle", "planned")) == "active"
            and not str(
                set_fields.get("primary_owner_user_id", "")
            ).strip()
        ):
            missing.append("primary_owner_user_id")
    elif target_kind == "work_package":
        if not str(set_fields.get("goal_and_boundary", "")).strip():
            missing.append("goal_and_boundary")
        if (
            proposal_kind != "member_new_work_package"
            and not str(
                set_fields.get("primary_owner_user_id", "")
            ).strip()
        ):
            missing.append("primary_owner_user_id")
    return tuple(missing)


def catalog_proposal_missing_fact(
    target_kind: str,
    missing_fields: Sequence[str],
) -> str:
    labels = {
        "goal_and_boundary": "goal and boundary",
        "verification_policy": "verification policy",
        "primary_owner_user_id": "primary owner",
    }
    descriptions = [labels[str(field)] for field in missing_fields]
    if len(descriptions) > 1:
        description = ", ".join(descriptions[:-1]) + " and " + descriptions[-1]
    else:
        description = descriptions[0]
    object_label = {
        "feature": "Feature",
        "work_package": "Work Package",
    }[target_kind]
    return (
        f"Define the proposed {object_label} {description} before Catalog "
        "adoption."
    )


def validate_work_catalog_proposal(value: Mapping[str, Any]) -> dict[str, Any]:
    proposal = _mapping(value, "proposal")
    _validate_json_bounds(proposal, "proposal")
    _assert_no_forbidden_fields(proposal)
    expected = {
        "proposal_schema",
        "proposal_id",
        "payload_hash",
        "project_id",
        "governed_scope_ref",
        "expected_acl_version",
        "observed_scope_lifecycle_epoch",
        "base_catalog_revision",
        "proposal_kind",
        "origin_work_package_selector",
        "target",
        "patch",
        "explicitness",
        "source",
        "missing_fact",
        "expires_at",
    }
    _require_exact_fields(proposal, expected, "work_catalog_proposal")
    if (
        proposal["proposal_schema"]
        != PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_proposal_schema_invalid"
        )
    _safe_id(_string(proposal, "proposal_id"), "proposal_id")
    validate_public_project_work_project_id(_string(proposal, "project_id"))
    _nonempty_string(proposal, "governed_scope_ref")
    _positive_int(proposal, "expected_acl_version")
    _positive_int(proposal, "observed_scope_lifecycle_epoch")
    _nonnegative_int(proposal, "base_catalog_revision")
    proposal_kind = _string(proposal, "proposal_kind")
    if proposal_kind not in {
        "maintainer_catalog_change",
        "member_scope_change",
        "member_new_work_package",
    }:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_proposal_kind_invalid"
        )
    explicitness = _string(proposal, "explicitness")
    if explicitness not in {"inferred", "ambiguous"}:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_proposal_explicitness_invalid"
        )
    missing_fact = _bounded_text(
        proposal["missing_fact"], "missing_fact"
    )
    _validate_payload_hash(proposal)
    target = validate_catalog_target(proposal["target"])
    origin_value = proposal["origin_work_package_selector"]
    origin: dict[str, Any] | None
    if proposal_kind == "maintainer_catalog_change":
        if origin_value is not None:
            raise PublicProjectWorkContractError(
                "public_project_work_maintainer_proposal_origin_forbidden"
            )
        origin = None
    else:
        origin = validate_public_project_work_target_selector(origin_value)
        if not origin["work_package_id"]:
            raise PublicProjectWorkContractError(
                "public_project_work_member_proposal_origin_package_required"
            )
        if (
            origin["project_id"] != proposal["project_id"]
            or origin["governed_scope_ref"]
            != proposal["governed_scope_ref"]
            or origin["acl_version"] != proposal["expected_acl_version"]
            or origin["lifecycle_epoch"]
            != proposal["observed_scope_lifecycle_epoch"]
            or origin["catalog_revision"]
            != proposal["base_catalog_revision"]
        ):
            raise PublicProjectWorkContractError(
                "public_project_work_member_proposal_origin_stale"
            )
    patch = _validate_catalog_patch(
        proposal["patch"],
        target_kind=target["target_kind"],
        allow_pending_feature_policy=True,
    )
    missing_formal_fields = catalog_proposal_formal_missing_fields(
        proposal_kind=proposal_kind,
        target_kind=str(target["target_kind"]),
        change_kind=str(patch["change_kind"]),
        set_fields=patch["set_fields"],
    )
    if missing_formal_fields and (
        explicitness != "ambiguous" or not missing_fact
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_incomplete_catalog_proposal_requires_clarification"
        )
    if proposal_kind == "member_scope_change":
        if (
            target["target_kind"] != "work_package"
            or target["feature_id"] != origin["feature_id"]
            or target["work_package_id"] != origin["work_package_id"]
            or patch["change_kind"] != "patch"
            or set(patch["set_fields"]) != {"goal_and_boundary"}
            or not str(
                patch["set_fields"].get("goal_and_boundary", "")
            ).strip()
        ):
            raise PublicProjectWorkContractError(
                "public_project_work_member_scope_proposal_invalid"
            )
    elif proposal_kind == "member_new_work_package":
        if (
            target["target_kind"] != "work_package"
            or target["feature_id"] != origin["feature_id"]
            or target["work_package_id"] == origin["work_package_id"]
            or patch["change_kind"] != "upsert"
            or set(patch["set_fields"])
            != {"title", "goal_and_boundary"}
            or not str(patch["set_fields"]["title"]).strip()
            or not str(
                patch["set_fields"]["goal_and_boundary"]
            ).strip()
        ):
            raise PublicProjectWorkContractError(
                "public_project_work_member_new_package_proposal_invalid"
            )
    return {
        **_json_clone(proposal),
        "proposal_kind": proposal_kind,
        "origin_work_package_selector": origin,
        "target": target,
        "patch": patch,
        "source": validate_public_project_work_source(proposal["source"]),
        "missing_fact": missing_fact,
        "expires_at": _offset_timestamp(
            proposal["expires_at"], "expires_at"
        ),
    }


def validate_public_project_work_target_selector(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    selector = _mapping(value, "target_selector")
    _require_exact_fields(
        selector, _TARGET_SELECTOR_FIELDS, "public_project_work_target_selector"
    )
    if selector["selector_version"] != PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION:
        raise PublicProjectWorkContractError(
            "public_project_work_target_selector_version_invalid"
        )
    result = _json_clone(selector)
    result["project_id"] = validate_public_project_work_project_id(
        _string(selector, "project_id")
    )
    result["feature_id"] = _string(selector, "feature_id")
    _safe_id(result["feature_id"], "feature_id")
    result["work_package_id"] = _bounded_text(
        selector["work_package_id"], "work_package_id", maximum=192
    )
    if result["work_package_id"]:
        _safe_id(result["work_package_id"], "work_package_id")
    result["governed_scope_ref"] = _nonempty_string(
        selector, "governed_scope_ref"
    )
    for field in ("acl_version", "lifecycle_epoch", "catalog_revision"):
        result[field] = _positive_int(selector, field)
    return result


def validate_public_project_work_selector(
    value: Mapping[str, Any],
    *,
    expected_project_id: str = "",
) -> dict[str, Any]:
    selector = _mapping(value, "selector")
    _require_exact_fields(
        selector, _PUBLIC_SELECTOR_FIELDS, "public_project_work_selector"
    )
    if selector["selector_version"] != PUBLIC_PROJECT_WORK_SELECTOR_VERSION:
        raise PublicProjectWorkContractError(
            "public_project_work_selector_version_invalid"
        )
    result = _json_clone(selector)
    kind = _string(selector, "object_kind")
    if kind not in {"catalog", "feature", "work_package"}:
        raise PublicProjectWorkContractError(
            "public_project_work_selector_object_kind_invalid"
        )
    result["object_kind"] = kind
    project_id = validate_public_project_work_project_id(
        _string(selector, "project_id")
    )
    if expected_project_id and project_id != expected_project_id:
        raise PublicProjectWorkContractError(
            "public_project_work_selector_project_mismatch"
        )
    result["project_id"] = project_id
    result["governed_scope_ref"] = _nonempty_string(
        selector, "governed_scope_ref"
    )
    for field in (
        "acl_version",
        "lifecycle_epoch",
        "query_view_generation",
    ):
        result[field] = _positive_int(selector, field)
    result["catalog_revision"] = _nonnegative_int(
        selector, "catalog_revision"
    )
    for field in ("feature_id", "work_package_id", "note_canonical_resource_id"):
        result[field] = _bounded_text(selector[field], field, maximum=192)
        if result[field]:
            _safe_id(result[field], field)
    result["note_revision"] = _nonnegative_int(selector, "note_revision")
    result["feature_progress_revision"] = _nonnegative_int(
        selector, "feature_progress_revision"
    )
    result["note_content_hash"] = _digest_or_empty(
        selector["note_content_hash"], "note_content_hash"
    )
    result["input_note_revision_set_digest"] = _digest_or_empty(
        selector["input_note_revision_set_digest"],
        "input_note_revision_set_digest",
    )
    result["object_read_digest"] = _digest_or_empty(
        selector["object_read_digest"], "object_read_digest"
    )
    if not result["object_read_digest"]:
        raise PublicProjectWorkContractError(
            "public_project_work_selector_read_digest_required"
        )
    if kind == "catalog":
        _require_empty_selector_fields(
            result,
            string_fields=(
                "feature_id",
                "work_package_id",
                "note_canonical_resource_id",
                "note_content_hash",
                "input_note_revision_set_digest",
            ),
            integer_fields=("note_revision", "feature_progress_revision"),
        )
    elif kind == "feature":
        if not result["feature_id"] or result["work_package_id"]:
            raise PublicProjectWorkContractError(
                "public_project_work_feature_selector_identity_invalid"
            )
        if (
            result["feature_progress_revision"] < 1
            or not result["input_note_revision_set_digest"]
        ):
            raise PublicProjectWorkContractError(
                "public_project_work_feature_selector_revision_invalid"
            )
        _require_empty_selector_fields(
            result,
            string_fields=(
                "work_package_id",
                "note_canonical_resource_id",
                "note_content_hash",
            ),
            integer_fields=("note_revision",),
        )
    else:
        if not result["feature_id"] or not result["work_package_id"]:
            raise PublicProjectWorkContractError(
                "public_project_work_package_selector_identity_invalid"
            )
        note_values = (
            bool(result["note_canonical_resource_id"]),
            result["note_revision"] > 0,
            bool(result["note_content_hash"]),
        )
        if any(note_values) and not all(note_values):
            raise PublicProjectWorkContractError(
                "public_project_work_package_selector_revision_invalid"
            )
        _require_empty_selector_fields(
            result,
            string_fields=("input_note_revision_set_digest",),
            integer_fields=("feature_progress_revision",),
        )
    return result


def validate_catalog_target(value: Any) -> dict[str, str]:
    target = _mapping(value, "catalog_target")
    fields = {"target_kind", "workstream_id", "feature_id", "work_package_id"}
    _require_exact_fields(target, fields, "catalog_target")
    result = {field: _string(target, field) for field in fields}
    kind = result["target_kind"]
    if kind not in {"workstream", "feature", "work_package"}:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_target_kind_invalid"
        )
    for field in ("workstream_id", "feature_id", "work_package_id"):
        if result[field]:
            _safe_id(result[field], field)
    valid = (
        kind == "workstream"
        and result["workstream_id"]
        and not result["feature_id"]
        and not result["work_package_id"]
    ) or (
        kind == "feature"
        and result["feature_id"]
        and not result["work_package_id"]
    ) or (
        kind == "work_package"
        and not result["workstream_id"]
        and result["feature_id"]
        and result["work_package_id"]
    )
    if not valid:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_target_identity_invalid"
        )
    return result


def validate_catalog_patch(value: Any, *, target_kind: str) -> dict[str, Any]:
    return _validate_catalog_patch(
        value,
        target_kind=target_kind,
        allow_pending_feature_policy=False,
    )


def catalog_patch_allowed_fields(target_kind: str) -> frozenset[str]:
    """Return the one authoritative field surface for a Catalog target."""

    allowed = {
        "workstream": frozenset(
            {
                "title",
                "aliases",
                "goal_and_boundary",
                "milestone_id",
                "planned_start",
                "planned_end",
                "business_lifecycle",
            }
        ),
        "feature": frozenset(
            {
                "workstream_id",
                "title",
                "aliases",
                "goal_and_boundary",
                "milestone_id",
                "module_id",
                "area",
                "release",
                "planned_start",
                "planned_end",
                "primary_owner_user_id",
                "participant_user_ids",
                "coordinator_user_ids",
                "dependency_feature_ids",
                "business_lifecycle",
                "current_stage_id",
                "verification_policy",
            }
        ),
        "work_package": frozenset(
            {
                "title",
                "aliases",
                "goal_and_boundary",
                "planned_start",
                "planned_end",
                "primary_owner_user_id",
                "contributor_user_ids",
                "reviewer_user_ids",
                "tester_user_ids",
                "acceptance_owner_user_ids",
                "dependency_work_package_ids",
                "required",
                "business_lifecycle",
                "current_stage_id",
                "stages",
                "bound_development_document_refs",
                "verification_policy",
            }
        ),
    }
    try:
        return allowed[target_kind]
    except KeyError as exc:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_target_kind_invalid"
        ) from exc


def _validate_catalog_patch(
    value: Any,
    *,
    target_kind: str,
    allow_pending_feature_policy: bool,
) -> dict[str, Any]:
    patch = _mapping(value, "catalog_patch")
    _require_exact_fields(patch, {"change_kind", "set_fields"}, "catalog_patch")
    change_kind = _string(patch, "change_kind")
    if change_kind not in {"upsert", "patch"}:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_change_kind_invalid"
        )
    set_fields = _mapping(patch["set_fields"], "catalog_patch.set_fields")
    allowed = catalog_patch_allowed_fields(target_kind)
    unknown = sorted(set(set_fields) - allowed)
    if unknown:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_patch_unknown_fields:"
            + ",".join(unknown)
        )
    if not set_fields:
        raise PublicProjectWorkContractError(
            "public_project_work_catalog_patch_empty"
        )
    normalized: dict[str, Any] = {}
    for field, item in set_fields.items():
        if field in {
            "aliases",
            "participant_user_ids",
            "coordinator_user_ids",
            "dependency_feature_ids",
            "contributor_user_ids",
            "reviewer_user_ids",
            "tester_user_ids",
            "acceptance_owner_user_ids",
            "dependency_work_package_ids",
        }:
            normalized[field] = _string_list(item, field)
        elif field == "stages":
            normalized[field] = validate_work_package_stages(item)
        elif field == "bound_development_document_refs":
            normalized[field] = validate_bound_development_document_refs(
                item
            )
        elif field == "required":
            if not isinstance(item, bool):
                raise PublicProjectWorkContractError(
                    "public_project_work_required_boolean_required"
                )
            normalized[field] = item
        elif field == "verification_policy":
            normalized[field] = validate_verification_policy(
                item, target_kind=target_kind
            )
        elif field == "business_lifecycle":
            lifecycle = _bounded_text(item, field, maximum=64)
            if lifecycle not in CATALOG_BUSINESS_LIFECYCLES:
                raise PublicProjectWorkContractError(
                    "public_project_work_catalog_lifecycle_invalid"
                )
            normalized[field] = lifecycle
        else:
            normalized[field] = _bounded_text(item, field)
            if field.endswith("_id") and normalized[field]:
                _safe_id(normalized[field], field)
    if change_kind == "upsert":
        if not str(normalized.get("title", "")).strip():
            raise PublicProjectWorkContractError(
                "public_project_work_catalog_upsert_title_required"
            )
        if not allow_pending_feature_policy:
            if target_kind == "feature":
                if not str(
                    normalized.get("goal_and_boundary", "")
                ).strip():
                    raise PublicProjectWorkContractError(
                        "public_project_work_feature_goal_and_boundary_required"
                    )
                if "verification_policy" not in normalized:
                    raise PublicProjectWorkContractError(
                        "public_project_work_feature_verification_policy_required"
                    )
                if (
                    normalized.get("business_lifecycle", "planned")
                    == "active"
                    and not str(
                        normalized.get("primary_owner_user_id", "")
                    ).strip()
                ):
                    raise PublicProjectWorkContractError(
                        "public_project_work_active_feature_primary_owner_required"
                    )
            elif target_kind == "work_package":
                if not str(
                    normalized.get("goal_and_boundary", "")
                ).strip():
                    raise PublicProjectWorkContractError(
                        "public_project_work_package_goal_and_boundary_required"
                    )
                if not str(
                    normalized.get("primary_owner_user_id", "")
                ).strip():
                    raise PublicProjectWorkContractError(
                        "public_project_work_package_primary_owner_required"
                    )
    return {"change_kind": change_kind, "set_fields": normalized}


def validate_work_package_stages(value: Any) -> list[dict[str, Any]]:
    values = _list(value, "stages")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in values:
        stage = _mapping(raw, "work_package_stage")
        _require_exact_fields(
            stage,
            {"stage_id", "title", "sequence"},
            "work_package_stage",
        )
        stage_id = _string(stage, "stage_id")
        _safe_id(stage_id, "stage_id")
        if stage_id in seen:
            raise PublicProjectWorkContractError(
                "public_project_work_stage_duplicate"
            )
        seen.add(stage_id)
        sequence = _positive_int(stage, "sequence")
        result.append(
            {
                "stage_id": stage_id,
                "title": _nonempty_text(stage["title"], "stage.title"),
                "sequence": sequence,
            }
        )
    if len({item["sequence"] for item in result}) != len(result):
        raise PublicProjectWorkContractError(
            "public_project_work_stage_sequence_duplicate"
        )
    return sorted(result, key=lambda item: (item["sequence"], item["stage_id"]))


def validate_bound_development_document_refs(
    value: Any,
) -> list[dict[str, str]]:
    values = _list(value, "bound_development_document_refs")
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in values:
        ref = _mapping(raw, "bound_development_document_ref")
        _require_exact_fields(
            ref,
            {
                "document_ref",
                "document_revision",
                "content_hash",
                "document_role",
            },
            "bound_development_document_ref",
        )
        document_ref = _nonempty_text(
            ref["document_ref"], "document_ref", maximum=512
        )
        document_segments = document_ref.split("/")
        if (
            _looks_like_absolute_path(document_ref)
            or "\\" in document_ref
            or any(
                not segment or segment in {".", ".."}
                for segment in document_segments
            )
            or not document_ref.casefold().endswith((".md", ".mdc"))
        ):
            raise PublicProjectWorkContractError(
                "public_project_work_document_ref_invalid"
            )
        document_revision = _nonempty_text(
            ref["document_revision"], "document_revision", maximum=512
        )
        identity = (document_ref, document_revision)
        if identity in seen:
            raise PublicProjectWorkContractError(
                "public_project_work_document_ref_duplicate"
            )
        seen.add(identity)
        result.append(
            {
                "document_ref": document_ref,
                "document_revision": document_revision,
                "content_hash": _digest(ref["content_hash"], "content_hash"),
                "document_role": _nonempty_text(
                    ref["document_role"], "document_role", maximum=128
                ),
            }
        )
    return result


def validate_verification_policy(
    value: Any, *, target_kind: str
) -> dict[str, Any]:
    policy = _mapping(value, "verification_policy")
    full_fields = {
        "verification_kind",
        "required_checks",
        "verification_owner_user_ids",
        "verification_role",
        "authorized_result_sources",
        "pass_condition",
        "delivery_subject_policy",
    }
    if target_kind == "feature":
        aggregation_mode = _string(policy, "aggregation_mode")
        if aggregation_mode == "derived_from_required_work_packages":
            _require_exact_fields(
                policy, {"aggregation_mode"}, "verification_policy"
            )
            return {"aggregation_mode": aggregation_mode}
        if aggregation_mode != "additional_required_checks":
            raise PublicProjectWorkContractError(
                "public_project_work_feature_verification_mode_invalid"
            )
        _require_exact_fields(
            policy,
            full_fields | {"aggregation_mode"},
            "verification_policy",
        )
    else:
        _require_exact_fields(policy, full_fields, "verification_policy")
    kind = _string(policy, "verification_kind")
    if kind not in VERIFICATION_KINDS:
        raise PublicProjectWorkContractError(
            "public_project_work_verification_kind_invalid"
        )
    checks = _list(policy["required_checks"], "required_checks")
    normalized_checks: list[dict[str, str]] = []
    seen_checks: set[str] = set()
    for raw in checks:
        check = _mapping(raw, "required_check")
        _require_exact_fields(check, {"check_id", "title"}, "required_check")
        check_id = _string(check, "check_id")
        _safe_id(check_id, "check_id")
        if check_id in seen_checks:
            raise PublicProjectWorkContractError(
                "public_project_work_required_check_duplicate"
            )
        seen_checks.add(check_id)
        normalized_checks.append(
            {
                "check_id": check_id,
                "title": _nonempty_text(check["title"], "required_check.title"),
            }
        )
    if not normalized_checks:
        raise PublicProjectWorkContractError(
            "public_project_work_required_checks_empty"
        )
    owners = _string_list(
        policy["verification_owner_user_ids"],
        "verification_owner_user_ids",
    )
    role = _bounded_text(policy["verification_role"], "verification_role", maximum=64)
    if role not in {"", "tester", "acceptance_owner"}:
        raise PublicProjectWorkContractError(
            "public_project_work_verification_role_invalid"
        )
    if not owners and not role:
        raise PublicProjectWorkContractError(
            "public_project_work_verification_owner_or_role_required"
        )
    if target_kind == "feature" and owners and not role:
        raise PublicProjectWorkContractError(
            "public_project_work_feature_verification_owner_role_required"
        )
    sources = _string_list(
        policy["authorized_result_sources"], "authorized_result_sources"
    )
    if set(sources) != {"authenticated_mcp_attestation"}:
        raise PublicProjectWorkContractError(
            "public_project_work_verification_source_invalid"
        )
    if policy["pass_condition"] != "all_required_checks_pass":
        raise PublicProjectWorkContractError(
            "public_project_work_pass_condition_invalid"
        )
    subject_policy = _mapping(
        policy["delivery_subject_policy"], "delivery_subject_policy"
    )
    _require_exact_fields(
        subject_policy,
        {"allowed_subject_kinds", "require_subject_digest"},
        "delivery_subject_policy",
    )
    subject_kinds = _string_list(
        subject_policy["allowed_subject_kinds"], "allowed_subject_kinds"
    )
    if not subject_kinds or not set(subject_kinds).issubset(
        DELIVERY_SUBJECT_KINDS
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_delivery_subject_policy_invalid"
        )
    if not isinstance(subject_policy["require_subject_digest"], bool):
        raise PublicProjectWorkContractError(
            "public_project_work_subject_digest_policy_boolean_required"
        )
    result = {
        "verification_kind": kind,
        "required_checks": normalized_checks,
        "verification_owner_user_ids": sorted(set(owners)),
        "verification_role": role,
        "authorized_result_sources": sources,
        "pass_condition": "all_required_checks_pass",
        "delivery_subject_policy": {
            "allowed_subject_kinds": sorted(set(subject_kinds)),
            "require_subject_digest": subject_policy[
                "require_subject_digest"
            ],
        },
    }
    if target_kind == "feature":
        result["aggregation_mode"] = "additional_required_checks"
    return result


def validate_delivery_subject_selector(value: Any) -> dict[str, Any]:
    selector = _mapping(value, "delivery_subject_selector")
    fields = {
        "subject_kind",
        "subject_id",
        "subject_revision",
        "subject_digest",
        "source_system",
        "observed_at",
    }
    _require_exact_fields(selector, fields, "delivery_subject_selector")
    kind = _string(selector, "subject_kind")
    if kind not in DELIVERY_SUBJECT_KINDS:
        raise PublicProjectWorkContractError(
            "public_project_work_delivery_subject_kind_invalid"
        )
    subject_id = _nonempty_text(
        selector["subject_id"], "subject_id", maximum=512
    )
    if _looks_like_absolute_path(subject_id):
        raise PublicProjectWorkContractError(
            "public_project_work_delivery_subject_locator_forbidden"
        )
    return {
        "subject_kind": kind,
        "subject_id": subject_id,
        "subject_revision": _nonempty_text(
            selector["subject_revision"], "subject_revision", maximum=512
        ),
        "subject_digest": _digest_or_empty(
            selector["subject_digest"], "subject_digest"
        ),
        "source_system": _nonempty_text(
            selector["source_system"], "source_system", maximum=128
        ),
        "observed_at": _offset_timestamp(
            selector["observed_at"], "observed_at"
        ),
    }


def validate_verification_check_results(
    value: Any, *, allow_empty: bool = False
) -> list[dict[str, Any]]:
    values = _list(value, "check_results")
    if not values and not allow_empty:
        raise PublicProjectWorkContractError(
            "public_project_work_check_results_required"
        )
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in values:
        item = _mapping(raw, "check_result")
        _require_exact_fields(
            item,
            {"check_id", "result", "summary", "evidence_refs"},
            "check_result",
        )
        check_id = _string(item, "check_id")
        _safe_id(check_id, "check_id")
        if check_id in seen:
            raise PublicProjectWorkContractError(
                "public_project_work_check_result_duplicate"
            )
        seen.add(check_id)
        outcome = _string(item, "result")
        if outcome not in VERIFICATION_RESULTS:
            raise PublicProjectWorkContractError(
                "public_project_work_check_result_invalid"
            )
        result.append(
            {
                "check_id": check_id,
                "result": outcome,
                "summary": _bounded_text(item["summary"], "summary"),
                "evidence_refs": validate_evidence_refs(item["evidence_refs"]),
            }
        )
    return result


def validate_verification_result_source(value: Any) -> dict[str, str]:
    source = _mapping(value, "result_source")
    _require_exact_fields(
        source, {"source_kind", "source_ref"}, "result_source"
    )
    if source["source_kind"] != "authenticated_mcp_attestation":
        raise PublicProjectWorkContractError(
            "public_project_work_result_source_invalid"
        )
    source_ref = _nonempty_text(
        source["source_ref"], "source_ref", maximum=512
    )
    if _looks_like_absolute_path(source_ref):
        raise PublicProjectWorkContractError(
            "public_project_work_result_source_locator_forbidden"
        )
    return {
        "source_kind": "authenticated_mcp_attestation",
        "source_ref": source_ref,
    }


def validate_public_project_work_source(value: Any) -> dict[str, Any]:
    source = _mapping(value, "source")
    _require_exact_fields(source, _SOURCE_FIELDS, "public_project_work_source")
    kind = _string(source, "source_kind")
    if kind not in {
        "authenticated_mcp",
        "conversation_window",
        "bound_document",
    }:
        raise PublicProjectWorkContractError(
            "public_project_work_source_kind_invalid"
        )
    source_id = _nonempty_text(source["source_id"], "source_id", maximum=512)
    if _looks_like_absolute_path(source_id):
        raise PublicProjectWorkContractError(
            "public_project_work_source_locator_forbidden"
        )
    revision = _nonempty_text(
        source["source_revision"], "source_revision", maximum=512
    )
    source_hash = _digest(source["source_hash"], "source_hash")
    return {
        "source_kind": kind,
        "source_id": source_id,
        "source_revision": revision,
        "source_hash": source_hash,
        "occurred_at": _offset_timestamp(
            source["occurred_at"], "occurred_at"
        ),
        "risk_flags": _string_list(source["risk_flags"], "risk_flags"),
    }


def validate_evidence_refs(value: Any) -> list[dict[str, Any]]:
    values = _list(value, "evidence_refs")
    result: list[dict[str, Any]] = []
    for raw in values:
        item = _mapping(raw, "evidence_ref")
        _require_exact_fields(item, _EVIDENCE_FIELDS, "evidence_ref")
        evidence_ref = _nonempty_text(
            item["evidence_ref"], "evidence_ref", maximum=512
        )
        if _looks_like_absolute_path(evidence_ref):
            raise PublicProjectWorkContractError(
                "public_project_work_evidence_locator_forbidden"
            )
        result.append(
            {
                "evidence_ref": evidence_ref,
                "evidence_kind": _nonempty_text(
                    item["evidence_kind"], "evidence_kind", maximum=128
                ),
                "digest": _digest(item["digest"], "evidence_digest"),
                "observed_at": _offset_timestamp(
                    item["observed_at"], "evidence_observed_at"
                ),
                "coverage": _string_list(item["coverage"], "coverage"),
            }
        )
    return result


def _validate_payload_hash(value: Mapping[str, Any]) -> None:
    payload_hash = _digest(value.get("payload_hash"), "payload_hash")
    calculated = public_project_work_payload_hash(value)
    if payload_hash != calculated:
        raise PublicProjectWorkContractError(
            "public_project_work_payload_hash_mismatch"
        )


def _require_target_project(selector: Mapping[str, Any], project_id: str) -> None:
    if selector.get("project_id") != project_id:
        raise PublicProjectWorkContractError(
            "public_project_work_target_project_mismatch"
        )


def _require_empty_selector_fields(
    value: Mapping[str, Any],
    *,
    string_fields: Sequence[str],
    integer_fields: Sequence[str],
) -> None:
    if any(value.get(field) for field in string_fields) or any(
        int(value.get(field, 0) or 0) != 0 for field in integer_fields
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_selector_branch_fields_invalid"
        )


def _assert_no_forbidden_fields(value: Any, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key)
            if key in _TRANSPORT_IDENTITY_FIELDS:
                raise PublicProjectWorkContractError(
                    "public_project_work_transport_identity_forbidden:"
                    + ".".join((*path, key))
                )
            if key in _FORBIDDEN_CONTENT_FIELDS:
                raise PublicProjectWorkContractError(
                    "public_project_work_sensitive_content_forbidden:"
                    + ".".join((*path, key))
                )
            _assert_no_forbidden_fields(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_no_forbidden_fields(item, (*path, str(index)))


def _validate_json_bounds(value: Any, path: str, *, depth: int = 0) -> None:
    if depth > MAX_PUBLIC_PROJECT_WORK_DEPTH:
        raise PublicProjectWorkContractError(
            f"public_project_work_payload_depth_exceeded:{path}"
        )
    if depth == 0:
        encoded = json.dumps(
            utf8_safe_json_value(value),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(encoded) > MAX_PUBLIC_PROJECT_WORK_PAYLOAD_BYTES:
            raise PublicProjectWorkContractError(
                "public_project_work_payload_too_large"
            )
    if isinstance(value, Mapping):
        if len(value) > MAX_PUBLIC_PROJECT_WORK_ARRAY_ITEMS:
            raise PublicProjectWorkContractError(
                f"public_project_work_object_too_large:{path}"
            )
        for key, item in value.items():
            _validate_json_bounds(item, f"{path}.{key}", depth=depth + 1)
    elif isinstance(value, list):
        if len(value) > MAX_PUBLIC_PROJECT_WORK_ARRAY_ITEMS:
            raise PublicProjectWorkContractError(
                f"public_project_work_array_too_large:{path}"
            )
        for index, item in enumerate(value):
            _validate_json_bounds(item, f"{path}[{index}]", depth=depth + 1)
    elif isinstance(value, str):
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise PublicProjectWorkContractError(
                f"public_project_work_text_utf8_invalid:{path}"
            ) from exc
        if size > MAX_PUBLIC_PROJECT_WORK_TEXT_BYTES:
            raise PublicProjectWorkContractError(
                f"public_project_work_text_too_large:{path}"
            )
    elif value is not None and not isinstance(value, (bool, int, float)):
        raise PublicProjectWorkContractError(
            f"public_project_work_json_type_invalid:{path}"
        )


def _require_exact_fields(
    value: Mapping[str, Any], expected: set[str] | frozenset[str], path: str
) -> None:
    actual = set(value)
    if actual != set(expected):
        unknown = sorted(actual - set(expected))
        missing = sorted(set(expected) - actual)
        if unknown:
            raise PublicProjectWorkContractError(
                f"{path}_unknown_fields:" + ",".join(unknown)
            )
        raise PublicProjectWorkContractError(
            f"{path}_missing_fields:" + ",".join(missing)
        )


def _mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise PublicProjectWorkContractError(f"{path}_object_required")
    return {str(key): item for key, item in value.items()}


def _list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise PublicProjectWorkContractError(f"{path}_array_required")
    if len(value) > MAX_PUBLIC_PROJECT_WORK_ARRAY_ITEMS:
        raise PublicProjectWorkContractError(f"{path}_array_too_large")
    return list(value)


def _string(value: Mapping[str, Any], field: str) -> str:
    raw = value.get(field)
    if not isinstance(raw, str):
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_string_required"
        )
    return raw


def _nonempty_string(value: Mapping[str, Any], field: str) -> str:
    return _nonempty_text(value.get(field), field)


def _bounded_text(value: Any, field: str, maximum: int = 24_000) -> str:
    if not isinstance(value, str):
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_string_required"
        )
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_utf8_invalid"
        ) from exc
    if size > maximum:
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_too_large"
        )
    return value


def _nonempty_text(value: Any, field: str, maximum: int = 24_000) -> str:
    result = _bounded_text(value, field, maximum=maximum)
    if not result.strip():
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_required"
        )
    return result


def _offset_timestamp(value: Any, field: str) -> str:
    result = _nonempty_text(value, field, maximum=128)
    try:
        parsed = datetime.fromisoformat(result.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_timestamp_invalid"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_timezone_required"
        )
    return result


def _string_list(value: Any, field: str) -> list[str]:
    values = _list(value, field)
    result: list[str] = []
    for item in values:
        text = _bounded_text(item, field, maximum=512)
        if not text:
            raise PublicProjectWorkContractError(
                f"public_project_work_{field}_empty_item"
            )
        result.append(text)
    if len(set(result)) != len(result):
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_duplicate"
        )
    return result


def _positive_int(value: Mapping[str, Any], field: str) -> int:
    result = _integer(value.get(field), field)
    if result < 1:
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_positive_required"
        )
    return result


def _nonnegative_int(value: Mapping[str, Any], field: str) -> int:
    result = _integer(value.get(field), field)
    if result < 0:
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_nonnegative_required"
        )
    return result


def _integer(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_integer_required"
        )
    return int(value)


def _digest(value: Any, field: str) -> str:
    result = _bounded_text(value, field, maximum=71)
    if _SHA256.fullmatch(result) is None:
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_digest_invalid"
        )
    return result


def _digest_or_empty(value: Any, field: str) -> str:
    result = _bounded_text(value, field, maximum=71)
    if result and _SHA256.fullmatch(result) is None:
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_digest_invalid"
        )
    return result


def _safe_id(value: str, field: str) -> None:
    if _SAFE_ID.fullmatch(value) is None:
        raise PublicProjectWorkContractError(
            f"public_project_work_{field}_invalid"
        )


def _looks_like_absolute_path(value: str) -> bool:
    text = str(value).strip().replace("\\", "/")
    return bool(
        text.startswith("/")
        or text.startswith("//")
        or text.casefold().startswith("file:")
        or re.match(r"^[A-Za-z]:/", text)
    )


def _json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


__all__ = [
    "ATTENTION_MODES",
    "CATALOG_BUSINESS_LIFECYCLES",
    "CONTRIBUTOR_ROLES",
    "DELIVERY_SUBJECT_KINDS",
    "OBSERVATION_KINDS",
    "PARTICIPATION_MODES",
    "PUBLIC_PROJECT_WORK_APPLICATION_RECEIPT_SCHEMA",
    "PUBLIC_PROJECT_WORK_ACTIONS",
    "PUBLIC_PROJECT_WORK_CATALOG_TRANSACTION_SCHEMA",
    "PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA",
    "PUBLIC_PROJECT_WORK_CONTRIBUTION_COMMAND_SCHEMA",
    "PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA",
    "PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA",
    "PUBLIC_PROJECT_WORK_PARTICIPATION_PREVIEW_SELECTOR_VERSION",
    "PUBLIC_PROJECT_WORK_ROUTE_SCOPE",
    "PUBLIC_PROJECT_WORK_QUERY_FILTER_FIELDS",
    "PUBLIC_PROJECT_WORK_QUERY_CURSOR_SCHEMA",
    "PUBLIC_PROJECT_WORK_SELECTOR_VERSION",
    "PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION",
    "PUBLIC_PROJECT_WORK_VERIFICATION_COMMAND_SCHEMA",
    "PublicProjectWorkContractError",
    "catalog_patch_allowed_fields",
    "catalog_proposal_formal_missing_fields",
    "catalog_proposal_missing_fact",
    "public_project_work_payload_hash",
    "validate_catalog_patch",
    "validate_catalog_target",
    "validate_bound_development_document_refs",
    "validate_delivery_subject_selector",
    "validate_evidence_refs",
    "validate_public_project_work_catalog_transaction",
    "validate_public_project_work_contribution_command",
    "validate_public_project_work_filters",
    "validate_public_project_work_query_cursor",
    "validate_public_project_work_observation",
    "validate_public_project_work_participation_command",
    "validate_public_project_work_selector",
    "validate_public_project_work_source",
    "validate_public_project_work_target_selector",
    "validate_public_project_work_verification_command",
    "validate_verification_policy",
    "validate_work_package_stages",
    "validate_work_catalog_proposal",
]
