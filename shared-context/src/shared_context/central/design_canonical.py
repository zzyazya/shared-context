from __future__ import annotations

from collections.abc import Mapping, Sequence
import re
from typing import Any

from ..contracts.governance import AuthenticatedPrincipal
from ..contracts.llm_transport import int_env, is_truthy_env
from .designs_vault import (
    CentralDesignVaultRepository as CentralGeneratedAssetRepository,
    GeneratedAssetAuthorizationError,
    GeneratedAssetValidationError,
    GeneratedRouteDecision,
)
from .steward_llm import (
    central_design_canonical_json,
    central_design_canonical_patch_json,
)


DESIGN_CANONICAL_CONTENT_MAX_BYTES = 262_144
DESIGN_CANONICAL_FULL_CANDIDATE_LIMIT = 2
DESIGN_CANONICAL_CANDIDATE_EXCERPT_BYTES = 6_000
_DECISIONS = {"new", "evolve", "duplicate", "conflict", "supersede"}
_STALE_ACTIONS = {"conflict", "rebase", "review"}
_NORMALIZED_FIELDS = {
    "title",
    "description",
    "summary",
    "tags",
    "intents",
    "object_aliases",
    "module_terms",
    "evolution_excerpt",
}
_SEARCH_FIELDS = {
    "subject",
    "summary",
    "evolution_excerpt",
    "module_terms",
    "tags",
    "intents",
    "question_types",
}
_ROUTE_MANIFEST_FIELDS = {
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
    "allowed_load_modes",
    "discover_principals",
    "read_principals",
}
_EVIDENCE_LIST_FIELDS = {
    "object_aliases",
    "binding_evidence_hashes",
    "source_workspace_ids",
    "source_refs",
    "source_episode_refs",
    "artifact_refs",
    "module_terms",
}


def apply_design_section_patches(
    current_content: str,
    *,
    new_summary: str,
    section_patches: Sequence[Mapping[str, Any]],
) -> str | None:
    """Deterministically apply incremental topic patches to a canonical Design Note."""

    text = str(current_content or "").replace("\r\n", "\n")
    parts = re.split(r"(?m)^##\s+演进过程[ \t]*$", text, maxsplit=1)
    if len(parts) != 2:
        return None
    before_history = parts[0]
    history_body = parts[1].strip()

    # Update ## 当前摘要 if present and new_summary is supplied.
    updated_summary = str(new_summary or "").strip()
    if updated_summary:
        summary_match = re.search(r"(?m)^##\s+当前摘要[ \t]*$", before_history)
        if summary_match:
            header_prefix = before_history[: summary_match.start()].rstrip()
            before_history = (
                (header_prefix + "\n\n" if header_prefix else "")
                + "## 当前摘要\n\n"
                + updated_summary
                + "\n\n"
            )
        else:
            before_history = (
                before_history.rstrip()
                + "\n\n## 当前摘要\n\n"
                + updated_summary
                + "\n\n"
            )

    # Parse existing ### 主题名 sections in order.
    topic_order: list[str] = []
    topic_entries: dict[str, list[str]] = {}
    preamble_lines: list[str] = []
    active_topic = ""
    for raw_line in history_body.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("### "):
            active_topic = stripped[4:].strip()
            if active_topic and active_topic not in topic_entries:
                topic_order.append(active_topic)
                topic_entries[active_topic] = []
        elif active_topic:
            if stripped:
                topic_entries[active_topic].append(raw_line.rstrip())
        else:
            if stripped:
                preamble_lines.append(raw_line.rstrip())

    if not section_patches:
        return None
    for patch in section_patches:
        topic = str(patch.get("topic", "")).strip()
        action = str(patch.get("action", "append")).strip().casefold()
        raw_entries = patch.get("entries", [])
        if not topic or not isinstance(raw_entries, list):
            return None
        cleaned_entries: list[str] = []
        for entry in raw_entries:
            line = " ".join(str(entry or "").split()).strip()
            if not line:
                continue
            if not line.startswith("- "):
                line = f"- {line}"
            cleaned_entries.append(line)
        if not cleaned_entries:
            continue
        if topic not in topic_entries:
            topic_order.append(topic)
            topic_entries[topic] = []
        if action == "replace":
            topic_entries[topic] = cleaned_entries
        else:
            existing_set = set(topic_entries[topic])
            for line in cleaned_entries:
                if line not in existing_set:
                    topic_entries[topic].append(line)
                    existing_set.add(line)

    rebuilt_sections: list[str] = []
    if preamble_lines:
        rebuilt_sections.append("\n".join(preamble_lines))
    for topic in topic_order:
        lines = topic_entries.get(topic, [])
        if not lines:
            continue
        rebuilt_sections.append(f"### {topic}\n\n" + "\n".join(lines))
    rebuilt_history = "\n\n".join(rebuilt_sections).strip()
    if not rebuilt_history:
        return None
    return (
        before_history.rstrip()
        + "\n\n## 演进过程\n\n"
        + rebuilt_history
        + "\n"
    )


def _zero_candidate_fast_path_raw(
    proposal: Mapping[str, Any],
    proposal_manifest: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Build a direct 'new' decision when no existing candidate can conflict."""

    if not is_truthy_env(
        "SHARED_CONTEXT_CENTRAL_DESIGN_ZERO_CANDIDATE_FAST_PATH",
        default=False,
    ):
        return None
    change_kind = str(
        dict(proposal.get("route_payload", {})).get("change_kind", "")
    )
    if change_kind == "artifact_identity_rebind":
        return None
    body = str(proposal.get("proposed_content_body", "")).strip()
    title = str(proposal_manifest.get("title", "")).strip()
    summary = str(proposal_manifest.get("summary", "")).strip()
    if not body or not title or not summary:
        return None
    return {
        "decision": "new",
        "target_candidate_id": "",
        "merged_content": str(proposal.get("proposed_content_body", "")),
        "normalized": {
            "title": title,
            "description": str(
                proposal_manifest.get("description", summary)
            ).strip()
            or summary,
            "summary": summary,
            "tags": list(proposal_manifest.get("tags", [])),
            "intents": list(proposal_manifest.get("intents", [])),
            "object_aliases": list(proposal_manifest.get("object_aliases", [])),
            "module_terms": list(proposal_manifest.get("module_terms", [])),
            "evolution_excerpt": str(
                proposal_manifest.get("evolution_excerpt", summary)
            ).strip()
            or summary,
        },
        "search_projection": {},
        "stale_base_action": "conflict",
        "reason": "zero_candidate_fast_path_first_canonical_revision",
    }


class CentralDesignCanonicalDecider:
    """Central LLM decision boundary for Design generated proposals.

    Candidate and content reads are re-authorized here.  The model receives no
    source locators or raw chat and cannot choose an identity outside the
    engineering-supplied ACL partition.
    """

    def __init__(
        self,
        repository: CentralGeneratedAssetRepository,
        *,
        full_candidate_limit: int = DESIGN_CANONICAL_FULL_CANDIDATE_LIMIT,
    ) -> None:
        self.repository = repository
        self.full_candidate_limit = max(
            1,
            min(4, int(full_candidate_limit)),
        )

    def __call__(self, value: dict[str, Any]) -> GeneratedRouteDecision:
        proposal = _mapping(value.get("proposal"), "design_decider_proposal")
        principal_value = _mapping(
            value.get("principal"),
            "design_decider_principal",
        )
        principal = AuthenticatedPrincipal(
            user_id=_required_string(principal_value, "user_id"),
            endpoint_id=_required_string(principal_value, "endpoint_id"),
            team_id=_required_string(principal_value, "team_id"),
        )
        current_value = value.get("current")
        current = (
            dict(_mapping(current_value, "design_decider_current"))
            if current_value is not None
            else None
        )
        raw_candidates = value.get("candidates")
        if not isinstance(raw_candidates, list):
            raise GeneratedAssetValidationError(
                "design_decider_candidates_array_required"
            )
        candidates = [
            dict(_mapping(item, "design_decider_candidate"))
            for item in raw_candidates
        ]

        allowed = {
            str(item.get("canonical_resource_id", "")): item
            for item in self.repository.candidate_manifests(
                principal,
                proposal,
            )
            if item.get("canonical_resource_id")
        }
        supplied = [
            item for item in [current, *candidates] if item is not None
        ]
        for item in supplied:
            resource_id = str(item.get("canonical_resource_id", ""))
            if not resource_id or resource_id not in allowed:
                raise GeneratedAssetAuthorizationError(
                    "design_canonical_candidate_partition_mismatch"
                )
        # Candidate ids arrive from an earlier engine snapshot.  Rehydrate the
        # current authoritative manifests after the ACL partition check so the
        # model never knowingly reasons over a revision that had already
        # advanced before this decision started.
        current = (
            dict(allowed[str(current["canonical_resource_id"])])
            if current is not None
            else None
        )
        candidates = [
            dict(allowed[str(item["canonical_resource_id"])])
            for item in candidates
        ]

        design_object = dict(
            dict(proposal.get("route_payload", {})).get(
                "design_object",
                {},
            )
        )
        object_key = str(design_object.get("design_object_key", ""))
        hydrated_by_id: dict[str, dict[str, Any]] = {}
        current_payload: dict[str, Any] | None = None
        if current is not None:
            current_payload = self._hydrate_candidate(
                principal,
                current,
                content_complete=True,
            )
            hydrated_by_id[str(current["canonical_resource_id"])] = (
                current_payload
            )

        complete_count = 0
        candidate_payloads: list[dict[str, Any]] = []
        for item in candidates:
            resource_id = str(item["canonical_resource_id"])
            if resource_id in hydrated_by_id:
                candidate_payloads.append(hydrated_by_id[resource_id])
                continue
            exact_object = (
                str(item.get("design_object_key", "")) == object_key
            )
            complete = (
                complete_count < self.full_candidate_limit
                and exact_object
            )
            hydrated = self._hydrate_candidate(
                principal,
                item,
                content_complete=complete,
            )
            if complete:
                complete_count += 1
            hydrated_by_id[resource_id] = hydrated
            candidate_payloads.append(hydrated)

        proposal_manifest = dict(
            dict(proposal.get("route_payload", {})).get("manifest", {})
        )
        if (
            current_payload and object_key
            and proposal.get("route_payload", {}).get("change_kind") == "extend"
            and current_payload["canonical_revision"] == proposal.get("base_canonical_revision")
            and current_payload["canonical_content_hash"] == proposal.get("base_canonical_content_hash")
            and current_payload["content"] == proposal.get("proposed_content_body")
            and all(
                current_payload["manifest"].get(key) == proposal_manifest.get(key)
                for key in ("design_object_key", "design_domain", "governed_scope_ref", "artifact_refs",
                            "artifact_members", "binding_evidence_hashes", "canonical_name", "summary",
                            "module_terms", "tags", "intents", "object_aliases")
            )
        ):
            return self._validated_result(
                {"decision": "duplicate", "target_candidate_id": current_payload["canonical_resource_id"],
                 "merged_content": "", "reason": "unchanged_bound_design_revision"},
                proposal, proposal_manifest, hydrated_by_id,
            )
        if current_payload is None and not candidate_payloads:
            fast_raw = _zero_candidate_fast_path_raw(proposal, proposal_manifest)
            if fast_raw is not None:
                return self._validated_result(
                    fast_raw,
                    proposal,
                    proposal_manifest,
                    hydrated_by_id,
                )
        llm_payload = {
            "proposal": {
                "proposal_id": str(proposal.get("proposal_id", "")),
                "change_kind": str(
                    dict(proposal.get("route_payload", {})).get(
                        "change_kind",
                        "",
                    )
                ),
                "proposed_content": str(
                    proposal.get("proposed_content_body", "")
                ),
                "manifest": proposal_manifest,
                "design_object": design_object,
                "base_canonical_revision": int(
                    proposal.get("base_canonical_revision", 0) or 0
                ),
                "base_canonical_content_hash": str(
                    proposal.get("base_canonical_content_hash", "")
                ),
            },
            "current": current_payload,
            "candidates": candidate_payloads,
            "limits": {
                "candidate_count": len(candidate_payloads),
                "full_candidate_count": sum(
                    1
                    for item in candidate_payloads
                    if item["content_complete"]
                ),
                "merged_content_max_bytes": DESIGN_CANONICAL_CONTENT_MAX_BYTES,
            },
        }
        change_kind = str(llm_payload["proposal"]["change_kind"])
        raw: dict[str, Any] | None = None
        if (
            is_truthy_env(
                "SHARED_CONTEXT_CENTRAL_DESIGN_INCREMENTAL_MERGE",
                default=False,
            )
            and current_payload is not None
            and current_payload.get("content_complete")
            and change_kind != "artifact_identity_rebind"
            and len(str(current_payload.get("content", "")))
            >= int_env(
                "SHARED_CONTEXT_CENTRAL_DESIGN_PATCH_MIN_CHARS",
                default=1200,
                minimum=200,
                maximum=32_000,
            )
            and "## 演进过程" in str(current_payload.get("content", ""))
        ):
            patch_raw = central_design_canonical_patch_json(llm_payload)
            patch_decision = str(patch_raw.get("decision", ""))
            patch_target = str(patch_raw.get("target_candidate_id", ""))
            if patch_decision == "evolve" and patch_target == str(
                current_payload["canonical_resource_id"]
            ):
                merged = apply_design_section_patches(
                    str(current_payload["content"]),
                    new_summary=str(patch_raw.get("new_summary", "")),
                    section_patches=patch_raw.get("section_patches", []),
                )
                if merged is not None:
                    raw = {
                        "decision": "evolve",
                        "target_candidate_id": patch_target,
                        "merged_content": merged,
                        "normalized": patch_raw.get("normalized", {}),
                        "search_projection": patch_raw.get(
                            "search_projection", {}
                        ),
                        "stale_base_action": patch_raw.get(
                            "stale_base_action", "rebase"
                        ),
                        "reason": patch_raw.get("reason", ""),
                    }
            elif patch_decision in {"duplicate", "conflict"}:
                raw = {
                    "decision": patch_decision,
                    "target_candidate_id": patch_target
                    if patch_decision == "duplicate"
                    else "",
                    "merged_content": "",
                    "normalized": patch_raw.get("normalized", {}),
                    "search_projection": patch_raw.get("search_projection", {}),
                    "stale_base_action": patch_raw.get(
                        "stale_base_action", "conflict"
                    ),
                    "reason": patch_raw.get("reason", ""),
                }
        if raw is None:
            raw = central_design_canonical_json(llm_payload)
        return self._validated_result(
            raw,
            proposal,
            proposal_manifest,
            hydrated_by_id,
        )

    def _hydrate_candidate(
        self,
        principal: AuthenticatedPrincipal,
        manifest: Mapping[str, Any],
        *,
        content_complete: bool,
    ) -> dict[str, Any]:
        resource_id = str(manifest.get("canonical_resource_id", ""))
        revision = int(manifest.get("latest_canonical_revision", 0) or 0)
        if not resource_id or revision < 1:
            raise GeneratedAssetValidationError(
                "design_canonical_candidate_revision_required"
            )
        partition = dict(manifest.get("acl_partition", {}))
        scope_ref = ""
        grant_id = ""
        if partition.get("kind") == "project":
            scope_ref = str(partition.get("scope_ref", ""))
            for candidate_grant_id, head in sorted(
                dict(dict(manifest.get("heads", {})).get(
                    "latest_shared",
                    {},
                )).items()
            ):
                if (
                    isinstance(head, Mapping)
                    and int(head.get("canonical_revision", 0) or 0)
                    == revision
                    and str(head.get("scope_ref", "")) == scope_ref
                    and str(head.get("state", "active")) == "active"
                ):
                    grant_id = str(candidate_grant_id)
                    break
            if not grant_id:
                raise GeneratedAssetAuthorizationError(
                    "design_canonical_candidate_active_grant_required"
                )
        read = self.repository.read(
            principal,
            resource_id,
            exact_revision=revision,
            operation="full_text",
            scope_ref=scope_ref,
            grant_id=grant_id,
        )
        content = str(read["content"])
        if content_complete:
            selected = content
        else:
            selected = _utf8_prefix(
                content,
                DESIGN_CANONICAL_CANDIDATE_EXCERPT_BYTES,
            )
        return {
            "canonical_resource_id": resource_id,
            "canonical_revision": revision,
            "canonical_content_hash": str(read["content_hash"]),
            "content": selected,
            "content_complete": content_complete,
            "manifest": {
                key: item
                for key, item in manifest.items()
                if key in _ROUTE_MANIFEST_FIELDS
                or key in {
                    "resource_type",
                    "route_scope",
                    "search_projection",
                }
            },
        }

    def _validated_result(
        self,
        raw: Any,
        proposal: Mapping[str, Any],
        proposal_manifest: Mapping[str, Any],
        candidates: Mapping[str, Mapping[str, Any]],
    ) -> GeneratedRouteDecision:
        decision = dict(_mapping(raw, "design_canonical_decision"))
        allowed_root = {
            "decision",
            "target_candidate_id",
            "merged_content",
            "normalized",
            "search_projection",
            "stale_base_action",
            "reason",
        }
        unknown = sorted(set(decision) - allowed_root)
        if unknown:
            raise GeneratedAssetValidationError(
                "design_canonical_decision_unknown_field:"
                + str(unknown[0])
            )
        code = str(decision.get("decision", ""))
        if code not in _DECISIONS:
            raise GeneratedAssetValidationError(
                "design_canonical_decision_invalid"
            )
        target_id = str(decision.get("target_candidate_id", ""))
        change_kind = str(
            dict(proposal.get("route_payload", {})).get(
                "change_kind", ""
            )
        )
        artifact_identity_rebind = (
            change_kind == "artifact_identity_rebind"
        )
        if code in {"new", "conflict"}:
            if target_id:
                raise GeneratedAssetValidationError(
                    "design_canonical_target_forbidden"
                )
        elif not target_id or target_id not in candidates:
            raise GeneratedAssetValidationError(
                "design_canonical_target_not_in_candidates"
            )
        if artifact_identity_rebind and (
            code != "evolve"
            or target_id
            != str(proposal.get("canonical_resource_id", ""))
        ):
            raise GeneratedAssetValidationError(
                "design_artifact_identity_rebind_requires_bound_evolution"
            )
        merged_content = str(decision.get("merged_content", ""))
        if code in {"evolve", "supersede"}:
            if not candidates[target_id].get("content_complete"):
                raise GeneratedAssetValidationError(
                    "design_canonical_merge_target_content_incomplete"
                )
            if not merged_content:
                raise GeneratedAssetValidationError(
                    "design_canonical_merged_content_required"
                )
        if code == "new" and not merged_content:
            merged_content = str(proposal.get("proposed_content_body", ""))
        if len(merged_content.encode("utf-8")) > DESIGN_CANONICAL_CONTENT_MAX_BYTES:
            raise GeneratedAssetValidationError(
                "design_canonical_merged_content_size_exceeded"
            )
        reason = str(decision.get("reason", "")).strip()
        if not reason:
            raise GeneratedAssetValidationError(
                "design_canonical_reason_required"
            )
        stale_action = str(
            decision.get("stale_base_action", "conflict")
        )
        if stale_action not in _STALE_ACTIONS:
            raise GeneratedAssetValidationError(
                "design_canonical_stale_base_action_invalid"
            )

        normalized = _closed_string_projection(
            decision.get("normalized", {}),
            _NORMALIZED_FIELDS,
            "design_canonical_normalized",
        )
        target_manifest = (
            dict(candidates[target_id]["manifest"])
            if target_id
            else {}
        )
        manifest = _merge_route_manifest(
            target_manifest,
            proposal_manifest,
            normalized,
            authoritative_identity_rebind=artifact_identity_rebind,
        )
        search = _closed_string_projection(
            decision.get("search_projection", {}),
            _SEARCH_FIELDS,
            "design_canonical_search_projection",
        )
        if not search:
            search = {
                "subject": str(manifest.get("title", "")),
                "summary": str(manifest.get("summary", "")),
                "evolution_excerpt": str(
                    manifest.get("evolution_excerpt", "")
                ),
                "module_terms": list(manifest.get("module_terms", [])),
                "tags": list(manifest.get("tags", [])),
                "intents": list(manifest.get("intents", [])),
                "question_types": [
                    "current_solution",
                    "design_rationale",
                    "module_change_reason",
                ],
            }
        if artifact_identity_rebind:
            search["subject"] = str(
                manifest.get("canonical_name")
                or manifest.get("title", "")
            )
        # Artifact members remain exact, readable related resources.  Their
        # full vocabulary must not become the parent Evolution object's
        # identity: a broad architecture document can otherwise make every
        # sibling Product/subsystem Note match the same thousands of terms.
        search["module_terms"] = _unique_strings(
            search.get("module_terms", []),
            manifest.get("module_terms", []),
        )[:100]

        if code == "duplicate":
            engine_action = "bind_existing"
        elif code == "conflict":
            engine_action = "no_commit"
        else:
            engine_action = "create_revision"
        observed_target = dict(candidates.get(target_id, {})) if target_id else {}
        return GeneratedRouteDecision(
            route_decision_code=code,
            engine_action=engine_action,
            canonical_resource_id=target_id,
            content=merged_content,
            manifest=manifest,
            search_projection=search,
            stale_base_action=stale_action,
            reason=reason[:1000],
            actual_candidate_id=target_id,
            observed_target_revision=int(
                observed_target.get("canonical_revision", 0) or 0
            ),
            observed_target_content_hash=str(
                observed_target.get("canonical_content_hash", "")
            ),
        )


def _merge_route_manifest(
    target: Mapping[str, Any],
    proposal: Mapping[str, Any],
    normalized: Mapping[str, Any],
    *,
    authoritative_identity_rebind: bool = False,
) -> dict[str, Any]:
    base = target or proposal
    merged = {
        key: _clone(item)
        for key, item in base.items()
        if key in _ROUTE_MANIFEST_FIELDS
    }
    for field in _EVIDENCE_LIST_FIELDS:
        merged[field] = _unique_strings(
            target.get(field, []),
            proposal.get(field, []),
        )
    merged["artifact_members"] = _unique_artifact_members(
        target.get("artifact_members", []),
        proposal.get("artifact_members", []),
    )
    if authoritative_identity_rebind:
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
        ):
            merged[field] = _clone(proposal.get(field))
    for key, item in normalized.items():
        merged[key] = _clone(item)
    return merged


def _closed_string_projection(
    value: Any,
    allowed: set[str],
    path: str,
) -> dict[str, Any]:
    if value in (None, {}):
        return {}
    raw = dict(_mapping(value, path))
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise GeneratedAssetValidationError(
            f"{path}_unknown_field:{unknown[0]}"
        )
    result: dict[str, Any] = {}
    for key, item in raw.items():
        if key in {
            "tags",
            "intents",
            "object_aliases",
            "module_terms",
            "question_types",
        }:
            if not isinstance(item, list) or any(
                not isinstance(member, str) for member in item
            ):
                raise GeneratedAssetValidationError(
                    f"{path}_{key}_string_array_required"
                )
            result[key] = _unique_strings(item)[:20]
        else:
            if not isinstance(item, str):
                raise GeneratedAssetValidationError(
                    f"{path}_{key}_string_required"
                )
            result[key] = item[:8_000]
    return result


def _unique_strings(*values: Any) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
            continue
        for item in value:
            if not isinstance(item, str):
                continue
            normalized = item.strip()
            if not normalized or normalized.casefold() in seen:
                continue
            seen.add(normalized.casefold())
            result.append(normalized)
    return result[:100]


def _artifact_member_identity_key(
    item: Mapping[str, Any],
) -> tuple[str, str] | None:
    artifact_ref = item.get("artifact_ref")
    ref = artifact_ref if isinstance(artifact_ref, Mapping) else {}
    view_id = str(
        item.get("canonical_view_id")
        or ref.get("artifact_view_id")
        or ""
    ).strip()
    if view_id:
        return ("view", view_id)
    resource_id = str(
        item.get("canonical_resource_id")
        or ref.get("artifact_id")
        or ""
    ).strip()
    if resource_id:
        return ("resource", resource_id)
    binding = str(item.get("binding_display") or "").strip().replace("\\", "/")
    if binding:
        return ("binding", binding.casefold())
    return None


def _unique_artifact_members(*values: Any) -> list[dict[str, Any]]:
    ordered_keys: list[tuple[str, str]] = []
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for value in values:
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, Mapping):
                continue
            key = _artifact_member_identity_key(item)
            if key is None:
                continue
            if key not in by_key:
                ordered_keys.append(key)
            by_key[key] = dict(item)
    return [by_key[key] for key in ordered_keys][-50:]


def _mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise GeneratedAssetValidationError(f"{path}_object_required")
    return value


def _required_string(value: Mapping[str, Any], key: str) -> str:
    result = value.get(key)
    if not isinstance(result, str) or not result:
        raise GeneratedAssetValidationError(
            f"design_decider_principal_{key}_required"
        )
    return result


def _utf8_prefix(value: str, max_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _clone(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _clone(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_clone(item) for item in value]
    return value


__all__ = ["CentralDesignCanonicalDecider"]
