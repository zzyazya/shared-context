from __future__ import annotations

import json
from fnmatch import fnmatchcase
import re
from typing import Any, Iterable, Mapping

from shared_context.contracts.utils import sha256_text, stable_id

from ..application.contracts import CheckpointDeclaration
from ..application.task_scope import declaration_applicability_scope
from ..domain.consumption_envelope import EvidenceClaim
from ..domain.evidence_binding import (
    BindingSourceApplicability,
    EvidenceBinding,
    EvidenceSubjectCoverage,
)
from ..domain.notification_decision import NotificationOpportunity
from ..domain.verification_outcome import VerificationOutcome


AUTHORITATIVE_READ_STATUSES = frozenset(
    {"ok", "readable_now", "summary_only"}
)
_BLOCKED_MARKERS = (
    "conflict",
    "contradiction",
    "gate_failed",
    "verification_failed",
    "not_satisfied",
)
_PERMANENT_UNAVAILABLE_MARKERS = (
    "permission_denied",
    "permission_revoked",
    "forbidden",
    "grant_revoked",
    "scope_closed",
    "lifecycle_closed",
    "project_closed",
    "project_not_found",
    "resource_not_found",
    "deleted",
)


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def selector_digest(selector: Mapping[str, Any]) -> str:
    return sha256_text(canonical_json(dict(selector)))


def candidate_kind(candidate: Mapping[str, Any]) -> str:
    source = candidate.get("source", {})
    metadata = source.get("metadata", {}) if isinstance(source, Mapping) else {}
    return str(
        candidate.get("resource_type")
        or candidate.get("resource_kind")
        or (metadata.get("resource_type") if isinstance(metadata, Mapping) else "")
        or "context_asset"
    )


def candidate_route(candidate: Mapping[str, Any]) -> str:
    source = candidate.get("source", {})
    metadata = source.get("metadata", {}) if isinstance(source, Mapping) else {}
    return str(
        candidate.get("route_scope")
        or (metadata.get("route_scope") if isinstance(metadata, Mapping) else "")
        or ""
    )


def candidate_selector(candidate: Mapping[str, Any]) -> dict[str, Any]:
    value = candidate.get("exact_selector", {})
    return dict(value) if isinstance(value, Mapping) else {}


def candidate_metadata(candidate: Mapping[str, Any]) -> dict[str, Any]:
    source = candidate.get("source", {})
    metadata = source.get("metadata", {}) if isinstance(source, Mapping) else {}
    return dict(metadata) if isinstance(metadata, Mapping) else {}


def candidate_string_values(
    candidate: Mapping[str, Any], *keys: str
) -> tuple[str, ...]:
    metadata = candidate_metadata(candidate)
    values: list[str] = []
    for key in keys:
        raw = candidate.get(key, metadata.get(key))
        items = raw if isinstance(raw, (list, tuple)) else (raw,)
        for item in items:
            if isinstance(item, str) and item.strip() and item.strip() not in values:
                values.append(item.strip())
    return tuple(values)


def candidate_claim_semantics(
    candidate: Mapping[str, Any], read_result: Mapping[str, Any]
) -> tuple[str, str]:
    metadata = candidate_metadata(candidate)
    key = str(
        read_result.get("comparison_key")
        or candidate.get("comparison_key")
        or metadata.get("comparison_key")
        or ""
    ).strip()[:512]
    value = str(
        read_result.get("semantic_value")
        or candidate.get("semantic_value")
        or metadata.get("semantic_value")
        or ""
    ).strip()[:1000]
    return (key, value) if key and value else ("", "")


def source_bound_context_types(
    candidate: Mapping[str, Any],
    read_result: Mapping[str, Any],
    *,
    allowed: frozenset[str],
    defaults: Iterable[str] = (),
) -> tuple[str, ...]:
    """Return an authority-backed semantic facet for one exact Binding.

    Exact-read output wins, followed by the recalled resource and its source
    metadata.  An explicit but unsupported/malformed facet fails closed to an
    empty claim instead of falling back to a broader resource-kind guess.
    """

    metadata = candidate_metadata(candidate)
    for source in (read_result, candidate, metadata):
        if not any(
            key in source
            for key in ("covered_context_types", "context_types")
        ):
            continue
        values: list[str] = []
        for key in ("covered_context_types", "context_types"):
            if key not in source:
                continue
            raw = source.get(key)
            items = raw if isinstance(raw, (list, tuple)) else (raw,)
            for item in items:
                if (
                    isinstance(item, str)
                    and item in allowed
                    and item not in values
                ):
                    values.append(item)
        return tuple(values)
    return tuple(
        dict.fromkeys(item for item in defaults if item in allowed)
    )


_SCOPE_TOKEN = re.compile(r"[a-z0-9]+|[\u3400-\u4dbf\u4e00-\u9fff]+")


def _scope_tokens(value: str) -> tuple[str, ...]:
    return tuple(_SCOPE_TOKEN.findall(value.casefold()))


def _contains_token_sequence(
    haystack: tuple[str, ...], needle: tuple[str, ...]
) -> bool:
    return bool(needle) and any(
        haystack[index : index + len(needle)] == needle
        for index in range(len(haystack) - len(needle) + 1)
    )


def _hierarchical_scope_match(expected: str, actual: str) -> bool:
    expected_tokens = _scope_tokens(expected)
    actual_tokens = _scope_tokens(actual)
    return _contains_token_sequence(
        actual_tokens, expected_tokens
    ) or _contains_token_sequence(expected_tokens, actual_tokens)


def _hierarchical_scope_covers(expected: str, actual: str) -> bool:
    """Return true only when the source fence contains the task entity."""

    return _contains_token_sequence(
        _scope_tokens(actual),
        _scope_tokens(expected),
    )


def _statement_matches_task(statement: str, task_material: str) -> bool:
    folded = statement.casefold()
    if any("\u3400" <= character <= "\u9fff" for character in folded):
        return len(folded) >= 2 and folded in task_material
    return _contains_token_sequence(
        _scope_tokens(task_material),
        _scope_tokens(folded),
    )


def candidate_applicability(
    candidate: Mapping[str, Any],
    declaration: CheckpointDeclaration,
) -> tuple[bool, str, tuple[str, ...]]:
    """Apply only explicit, inspectable applicability fences.

    Free-form ``applicability`` text is carried as a precondition, not guessed
    into a hard rule.  Structured module/file/phase/tool fields are hard
    fences, and an explicit anti-applicability phrase vetoes a matching task.
    """

    source_scope = binding_source_applicability(candidate)
    modules = source_scope.modules
    file_patterns = source_scope.file_patterns
    features = source_scope.features
    phases = source_scope.phases
    tools = source_scope.tools
    applicability = source_scope.advisory_statements
    anti = source_scope.anti_statements

    task_modules = tuple(
        item.casefold() for item in declaration.task_understanding.modules
    )
    task_files = tuple(
        item.replace("\\", "/").casefold()
        for item in declaration.task_understanding.files
    )
    task_features = tuple(
        item.casefold() for item in declaration.task_understanding.features
    )
    entity_material = (*task_modules, *task_files, *task_features)
    task_material = " ".join(
        (
            declaration.task_understanding.goal,
            declaration.task_understanding.task_phase,
            declaration.consumption_request.output_target,
            *declaration.planned_actions,
            *entity_material,
        )
    ).casefold()

    for statement in anti:
        if _statement_matches_task(statement, task_material):
            return False, "anti_applicability_matched", applicability

    if modules:
        matched = any(
            _hierarchical_scope_match(expected, actual)
            for expected in modules
            for actual in task_modules
            if actual
        )
        if not matched:
            return False, "module_not_applicable", applicability

    if file_patterns:
        normalized_patterns = tuple(
            item.replace("\\", "/").casefold() for item in file_patterns
        )
        if not task_files or not any(
            fnmatchcase(path, pattern)
            or fnmatchcase(path.rsplit("/", 1)[-1], pattern)
            for path in task_files
            for pattern in normalized_patterns
        ):
            return False, "file_not_applicable", applicability

    if features:
        matched = any(
            _hierarchical_scope_match(expected, actual)
            for expected in features
            for actual in task_features
            if actual
        )
        if not matched:
            return False, "feature_not_applicable", applicability

    if phases and declaration.task_understanding.task_phase.casefold() not in {
        item.casefold() for item in phases
    }:
        return False, "task_phase_not_applicable", applicability

    if tools and not any(
        _statement_matches_task(item, task_material) for item in tools
    ):
        return False, "tool_not_applicable", applicability

    return True, "applicable", applicability


def _normalized_source_values(
    values: Iterable[str], *, file_pattern: bool = False
) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                (
                    item.replace("\\", "/").casefold()
                    if file_pattern
                    else item.casefold()
                )
                for item in values
                if item
            }
        )
    )


def binding_source_applicability(
    candidate: Mapping[str, Any],
) -> BindingSourceApplicability:
    """Persist every source-authored input used by applicability checks."""

    return BindingSourceApplicability(
        modules=_normalized_source_values(
            candidate_string_values(candidate, "applicable_modules")
        ),
        file_patterns=_normalized_source_values(
            candidate_string_values(
                candidate, "applicable_files", "file_patterns"
            ),
            file_pattern=True,
        ),
        features=_normalized_source_values(
            candidate_string_values(candidate, "applicable_features")
        ),
        phases=_normalized_source_values(
            candidate_string_values(
                candidate, "applicable_phases", "task_phases"
            )
        ),
        tools=_normalized_source_values(
            candidate_string_values(candidate, "applicable_tools")
        ),
        anti_statements=_normalized_source_values(
            candidate_string_values(
                candidate,
                "anti_applicability",
                "central_anti_applicability",
            )
        ),
        advisory_statements=_normalized_source_values(
            candidate_string_values(
                candidate,
                "applicability",
                "central_applicability",
            )
        ),
    )


def source_applicability_candidate_fields(
    scope: BindingSourceApplicability,
) -> dict[str, list[str]]:
    """Reconstruct only closed typed fences for exact revalidation."""

    return {
        "applicable_modules": list(scope.modules),
        "applicable_files": list(scope.file_patterns),
        "applicable_features": list(scope.features),
        "applicable_phases": list(scope.phases),
        "applicable_tools": list(scope.tools),
        "anti_applicability": list(scope.anti_statements),
        "applicability": list(scope.advisory_statements),
    }


def candidate_covers_declaration_scope(
    candidate: Mapping[str, Any],
    declaration: CheckpointDeclaration,
) -> tuple[bool, str]:
    """Require explicit entity fences to cover the full declared task.

    ``context_needs`` are not entity-qualified.  A source that covers only
    one of several declared entities may still produce bounded guidance, but
    it cannot grant a global completion-context type.  Multiple partial
    sources are likewise never guessed into whole-task coverage.
    """

    source_scope = binding_source_applicability(candidate)
    task_modules = tuple(
        item.casefold() for item in declaration.task_understanding.modules
    )
    task_files = tuple(
        item.replace("\\", "/").casefold()
        for item in declaration.task_understanding.files
    )
    task_features = tuple(
        item.casefold() for item in declaration.task_understanding.features
    )
    has_explicit_entity_fence = bool(
        source_scope.modules
        or source_scope.file_patterns
        or source_scope.features
    )
    if has_explicit_entity_fence and task_modules and not source_scope.modules:
        return False, "partial_applicability_scope:modules"
    if has_explicit_entity_fence and task_files and not source_scope.file_patterns:
        return False, "partial_applicability_scope:files"
    if has_explicit_entity_fence and task_features and not source_scope.features:
        return False, "partial_applicability_scope:features"
    if source_scope.modules and any(
        not any(
            _hierarchical_scope_covers(expected, actual)
            for expected in source_scope.modules
        )
        for actual in task_modules
    ):
        return False, "partial_applicability_scope:modules"
    if source_scope.file_patterns and any(
        not any(
            fnmatchcase(path, pattern)
            or fnmatchcase(path.rsplit("/", 1)[-1], pattern)
            for pattern in source_scope.file_patterns
        )
        for path in task_files
    ):
        return False, "partial_applicability_scope:files"
    if source_scope.features and any(
        not any(
            _hierarchical_scope_covers(expected, actual)
            for expected in source_scope.features
        )
        for actual in task_features
    ):
        return False, "partial_applicability_scope:features"
    return True, "complete_applicability_scope"


def candidate_binding_id(candidate: Mapping[str, Any]) -> str:
    return str(candidate.get("_assist_binding_id", ""))


def is_revalidation_candidate(candidate: Mapping[str, Any]) -> bool:
    return candidate.get("_assist_revalidation") is True


def is_recalled_current_candidate(candidate: Mapping[str, Any]) -> bool:
    return candidate.get("_assist_recalled_current") is True


def existing_binding_for_candidate(
    candidate: Mapping[str, Any], aggregate: Any
) -> EvidenceBinding | None:
    binding_id = candidate_binding_id(candidate)
    if not binding_id:
        return None
    lease = getattr(aggregate, "context_lease", None)
    return next(
        (
            item
            for item in getattr(lease, "bindings", ())
            if item.binding_id == binding_id
        ),
        None,
    )


def authority_result_material(value: Mapping[str, Any]) -> str:
    return " ".join(
        str(value.get(key, ""))
        for key in ("status", "reason", "code", "error")
    ).casefold()


def authority_result_terminal(value: Mapping[str, Any]) -> bool:
    material = authority_result_material(value)
    return any(marker in material for marker in _PERMANENT_UNAVAILABLE_MARKERS)


def authoritative_read_outcome(
    value: Mapping[str, Any],
    *,
    reason_prefix: str,
    evidence_present: bool,
) -> VerificationOutcome:
    status = str(value.get("status", "")).casefold()
    material = authority_result_material(value)
    if any(marker in material for marker in _BLOCKED_MARKERS):
        return VerificationOutcome(
            "blocked", (f"{reason_prefix}.authority_conflict",)
        )
    if status in AUTHORITATIVE_READ_STATUSES:
        return VerificationOutcome(
            "passed" if evidence_present else "incomplete",
            (
                f"{reason_prefix}.authoritative_read_passed"
                if evidence_present
                else f"{reason_prefix}.evidence_missing"
            ,),
        )
    if status == "partial":
        return VerificationOutcome(
            "incomplete", (f"{reason_prefix}.authoritative_read_partial",)
        )
    if "permission" in material or "forbidden" in material or "grant" in material:
        reason = f"{reason_prefix}.permission_unavailable"
    elif "stale" in material or "mismatch" in material:
        reason = f"{reason_prefix}.selector_stale"
    elif "pending" in material:
        reason = f"{reason_prefix}.authority_pending"
    elif "not_found" in material or "missing" in material:
        reason = f"{reason_prefix}.resource_unavailable"
    else:
        reason = f"{reason_prefix}.authority_unavailable"
    return VerificationOutcome("unavailable", (reason,))


def authority_permission_signal(
    value: Mapping[str, Any],
    *,
    route_scope: str,
    subject_ref: str,
) -> NotificationOpportunity | None:
    """Normalize a raw authority denial while Route semantics are available.

    This intentionally lives beside authoritative-read normalization.  The
    kernel receives a typed signal and never reverse-engineers permission
    meaning from a presentation-oriented ``skipped.reason`` string.
    """

    material = authority_result_material(value)
    if not any(
        marker in material
        for marker in (
            "permission",
            "forbidden",
            "grant_revoked",
            "unauthorized",
            "access_denied",
        )
    ):
        return None
    identity = {
        "kind": "permission_boundary",
        "route_scope": str(route_scope),
        "subject_ref": str(subject_ref),
        "status": str(value.get("status", "")),
        "reason": str(value.get("reason", "")),
        "code": str(value.get("code", "")),
    }
    return NotificationOpportunity(
        notice_key=sha256_text(canonical_json(identity)),
        notice_kind="permission_boundary",
        message=(
            "当前动作所需的一项权威上下文受权限边界限制；"
            "系统没有绕过权限，也不能把缺失内容当作已验证事实。"
        ),
    )


def candidate_title(candidate: Mapping[str, Any]) -> str:
    return str(candidate.get("title") or candidate.get("canonical_name") or candidate.get("resource_id") or "上下文资源")[:1000]


def read_claim(read_result: Mapping[str, Any]) -> str:
    for key in ("summary", "content", "lines"):
        value = read_result.get(key)
        if isinstance(value, str) and value.strip():
            return compact_claim(value)
        if isinstance(value, list):
            text = "\n".join(str(item) for item in value if str(item).strip())
            if text:
                return compact_claim(text)
    matches = read_result.get("matches")
    if isinstance(matches, list):
        text_parts: list[str] = []
        for item in matches:
            if isinstance(item, Mapping):
                text_parts.append(
                    str(item.get("text") or item.get("line") or item.get("excerpt") or "")
                )
            elif isinstance(item, str):
                text_parts.append(item)
        text = "\n".join(part for part in text_parts if part.strip())
        if text:
            return compact_claim(text)
    return ""


def compact_claim(value: str, maximum: int = 1800) -> str:
    text = re.sub(r"\s+", " ", value).strip()
    if len(text) <= maximum:
        return text
    return text[: maximum - 1].rstrip() + "…"


def selector_fences(selector: Mapping[str, Any]) -> tuple[str, str, str]:
    selected = dict(selector)
    digest = selector_digest(selected)
    content = str(
        selected.get("content_digest")
        or selected.get("expected_content_hash")
        or selected.get("full_content_digest")
        or selected.get("manifest_digest")
        or digest
    )
    permission_material = {
        key: selected.get(key)
        for key in (
            "scope_ref",
            "grant_id",
            "acl_version",
            "principal_fingerprint",
            "plane",
        )
        if key in selected
    }
    lifecycle_material = {
        key: selected.get(key)
        for key in (
            "scope_lifecycle_epoch",
            "lifecycle_epoch",
            "canonical_revision",
            "canonical_record_revision",
            "canonical_view_revision",
            "local_revision",
            "catalog_revision",
            "query_view_generation",
            "note_revision",
        )
        if key in selected
    }
    permission = "permission:" + sha256_text(canonical_json(permission_material or {"selector": digest}))
    lifecycle = "lifecycle:" + sha256_text(canonical_json(lifecycle_material or {"selector": digest}))
    return content, permission, lifecycle


def make_binding(
    *,
    declaration: CheckpointDeclaration,
    route_scope: str,
    resource_kind: str,
    resource_id: str,
    covered_context_types: tuple[str, ...],
    source_applicability: BindingSourceApplicability,
    exact_selector: Mapping[str, Any],
    fragment_locator: str,
    usage_role: str,
    invalidation_keys: tuple[str, ...],
    subject_coverage: tuple[EvidenceSubjectCoverage, ...] = (),
    existing_binding: EvidenceBinding | None = None,
) -> EvidenceBinding:
    selector = dict(exact_selector)
    context_types = tuple(dict.fromkeys(covered_context_types))
    applicability_scope = declaration_applicability_scope(declaration)
    content, permission, lifecycle = selector_fences(selector)
    normalized_invalidation_keys = tuple(dict.fromkeys(invalidation_keys))
    # Scope is a separate, typed fence.  The semantic coverage key must stay
    # stable when task entities change so a successfully revalidated Binding
    # can atomically retire its predecessor.
    coverage_key = f"{resource_kind}:{resource_id}"
    if (
        existing_binding is not None
        and existing_binding.state in {"valid", "dirty"}
        and existing_binding.route_scope == route_scope
        and existing_binding.resource_kind == resource_kind
        and existing_binding.resource_id == resource_id
        and existing_binding.coverage_key == coverage_key
        and existing_binding.covered_context_types == context_types
        and existing_binding.applicability_scope == applicability_scope
        and existing_binding.source_applicability == source_applicability
        and existing_binding.exact_selector == selector
        and existing_binding.fragment_locator == fragment_locator
        and existing_binding.usage_role == usage_role
        and existing_binding.content_fence == content
        and existing_binding.permission_fence == permission
        and existing_binding.lifecycle_fence == lifecycle
        and existing_binding.invalidation_keys == normalized_invalidation_keys
        and existing_binding.subject_coverage == subject_coverage
    ):
        # Re-reading the same immutable selector refreshes the existing
        # evidence identity. Recomputing coverage from the declaration's
        # current first module could otherwise keep the same Binding ID while
        # mutating its coverage_key, which Aggregate successor validation must
        # reject.
        return existing_binding.transition("valid")
    binding_seed = canonical_json(
        {
            "task_id": declaration.task_id or declaration.request_id,
            "task_generation": declaration.task_generation or 1,
            "checkpoint_request_id": declaration.request_id,
            "selector": selector,
            "fragment": fragment_locator,
            "route": route_scope,
            "resource_kind": resource_kind,
            "resource_id": resource_id,
            "coverage_key": coverage_key,
            "covered_context_types": context_types,
            "applicability_scope": applicability_scope.to_dict(),
            "source_applicability": source_applicability.to_dict(),
            "usage_role": usage_role,
            "content_fence": content,
            "permission_fence": permission,
            "lifecycle_fence": lifecycle,
            "invalidation_keys": normalized_invalidation_keys,
            "subject_coverage": [item.to_dict() for item in subject_coverage],
        }
    )
    return EvidenceBinding(
        binding_id=stable_id("binding", binding_seed),
        coverage_key=coverage_key,
        route_scope=route_scope,
        resource_kind=resource_kind,
        resource_id=resource_id,
        covered_context_types=context_types,
        applicability_scope=applicability_scope,
        source_applicability=source_applicability,
        exact_selector=selector,
        fragment_locator=fragment_locator,
        usage_role=usage_role,
        content_fence=content,
        permission_fence=permission,
        lifecycle_fence=lifecycle,
        invalidation_keys=normalized_invalidation_keys,
        subject_coverage=subject_coverage,
        state="valid",
    )


def make_claim(
    *,
    selector: Mapping[str, Any],
    fragment_locator: str,
    claim: str,
    role: str,
    boundaries: Iterable[str],
    must_not_claim: Iterable[str] = (),
    comparison_key: str = "",
    semantic_value: str = "",
) -> EvidenceClaim:
    return EvidenceClaim.from_evidence(
        exact_selector=dict(selector),
        fragment_locator=fragment_locator,
        claim=compact_claim(claim),
        role=role,
        boundaries=tuple(dict.fromkeys(str(item) for item in boundaries if str(item))),
        must_not_claim=tuple(
            dict.fromkeys(str(item) for item in must_not_claim if str(item))
        ),
        comparison_key=comparison_key,
        semantic_value=semantic_value,
    )


def exact_selector_already_known(
    selector: Mapping[str, Any], declaration: CheckpointDeclaration, aggregate: Any
) -> bool:
    digest = selector_digest(selector)
    for item in declaration.known_evidence:
        if item.exact_selector and selector_digest(item.exact_selector) == digest:
            return True
    lease = getattr(aggregate, "context_lease", None)
    for binding in getattr(lease, "bindings", ()):
        if getattr(binding, "state", "") == "valid" and selector_digest(
            binding.exact_selector
        ) == digest:
            return True
    return False


def same_window_echo(candidate: Mapping[str, Any], declaration: CheckpointDeclaration) -> bool:
    if declaration.conversation_coverage.memory_status != "active":
        return False
    source = candidate.get("source", {})
    metadata = source.get("metadata", {}) if isinstance(source, Mapping) else {}
    hashed_origin = str(
        candidate.get("origin_window_id_hash")
        or candidate.get("window_id_hash")
        or (
            metadata.get("origin_window_id_hash")
            if isinstance(metadata, Mapping)
            else ""
        )
        or (
            metadata.get("window_id_hash")
            if isinstance(metadata, Mapping)
            else ""
        )
    )
    origin = str(
        hashed_origin
        or candidate.get("source_window_ref")
        or candidate.get("origin_window_ref")
        or (metadata.get("source_window_ref") if isinstance(metadata, Mapping) else "")
        or (metadata.get("origin_window_ref") if isinstance(metadata, Mapping) else "")
    )
    if not origin or origin != declaration.conversation_coverage.window_ref:
        return False
    identity_reliable = bool(
        hashed_origin
        or candidate.get("window_identity_reliable") is True
        or (
            metadata.get("window_identity_reliable") is True
            if isinstance(metadata, Mapping)
            else False
        )
    )
    if not identity_reliable:
        return False
    authoritative_delta = bool(
        candidate.get("new_authoritative_delta")
        or (metadata.get("new_authoritative_delta") if isinstance(metadata, Mapping) else False)
    )
    return not authoritative_delta


def applies_to(declaration: CheckpointDeclaration) -> tuple[str, ...]:
    values = declaration.task_understanding.entity_refs()
    if values:
        return values[:64]
    workspace = declaration.workspace_ref.workspace_id or declaration.workspace_ref.workspace_path
    return (f"workspace:{workspace}",)


def capability_for(
    declaration: CheckpointDeclaration, supported: frozenset[str], default: str
) -> str:
    for item in declaration.consumption_request.capabilities:
        if item in supported:
            return item
    return default


__all__ = [
    "AUTHORITATIVE_READ_STATUSES",
    "applies_to",
    "authority_permission_signal",
    "authority_result_material",
    "authority_result_terminal",
    "authoritative_read_outcome",
    "candidate_binding_id",
    "candidate_applicability",
    "candidate_covers_declaration_scope",
    "candidate_claim_semantics",
    "candidate_kind",
    "candidate_metadata",
    "candidate_route",
    "candidate_selector",
    "candidate_string_values",
    "candidate_title",
    "capability_for",
    "canonical_json",
    "compact_claim",
    "exact_selector_already_known",
    "existing_binding_for_candidate",
    "is_recalled_current_candidate",
    "is_revalidation_candidate",
    "binding_source_applicability",
    "make_binding",
    "make_claim",
    "read_claim",
    "same_window_echo",
    "selector_digest",
    "selector_fences",
    "source_applicability_candidate_fields",
    "source_bound_context_types",
]
