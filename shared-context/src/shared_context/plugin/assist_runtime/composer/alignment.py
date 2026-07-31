from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping

from ....contracts.utils import sha256_text, stable_id, utf8_safe_json_value
from .contracts import (
    CATALOG_PROPOSAL_SCHEMA,
    CatalogSnapshot,
    ComposerContractError,
    WorkFact,
    canonical_json,
)
from .evidence_graph import EvidenceNode, SourceEvidenceGraph


@dataclass(frozen=True)
class AlignmentOption:
    option_id: str
    label: str
    value: str

    def to_dict(self) -> dict[str, str]:
        return {
            "option_id": self.option_id,
            "label": self.label,
            "value": self.value,
        }


@dataclass(frozen=True)
class AlignmentIssue:
    issue_id: str
    decision_class: str
    code: str
    subject_key: str
    question: str
    default_value: str
    options: tuple[AlignmentOption, ...]
    resolution_path: str
    affected_fact_ids: tuple[str, ...]

    @classmethod
    def create(
        cls,
        *,
        decision_class: str,
        code: str,
        subject_key: str,
        question: str,
        default_value: str = "",
        options: tuple[AlignmentOption, ...] = (),
        resolution_path: str = "",
        affected_fact_ids: tuple[str, ...] = (),
    ) -> "AlignmentIssue":
        if decision_class not in {
            "evidence_sufficient",
            "reversible_default",
            "deferrable",
            "blocking_authority_fact",
        }:
            raise ValueError("catalog_alignment_decision_class_invalid")
        material = {
            "class": decision_class,
            "code": code,
            "subject": subject_key,
            "path": resolution_path,
            "facts": sorted(affected_fact_ids),
        }
        return cls(
            stable_id("alignment_issue", canonical_json(material)),
            decision_class,
            code,
            subject_key,
            question,
            default_value,
            options,
            resolution_path,
            affected_fact_ids,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_id": self.issue_id,
            "decision_class": self.decision_class,
            "code": self.code,
            "subject_key": self.subject_key,
            "question": self.question,
            "default_value": self.default_value,
            "options": [item.to_dict() for item in self.options],
            "resolution_path": self.resolution_path,
            "affected_fact_ids": list(self.affected_fact_ids),
        }


@dataclass(frozen=True)
class CatalogProposal:
    schema: str
    project_id: str
    base_catalog_revision: int
    exact_catalog_selector_digest: str
    candidate_business_args: dict[str, Any]
    operation_provenance: dict[str, tuple[dict[str, Any], ...]]
    execution_plan_items: tuple[dict[str, Any], ...]
    contribution_hints: tuple[dict[str, Any], ...]
    verification_hints: tuple[dict[str, Any], ...]
    duplicates: tuple[dict[str, Any], ...]
    ignored: tuple[dict[str, Any], ...]
    issues: tuple[AlignmentIssue, ...]
    proposal_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "project_id": self.project_id,
            "base_catalog_revision": self.base_catalog_revision,
            "exact_catalog_selector_digest": self.exact_catalog_selector_digest,
            "candidate_business_args": utf8_safe_json_value(
                self.candidate_business_args
            ),
            "operation_provenance": {
                key: list(values)
                for key, values in sorted(self.operation_provenance.items())
            },
            "execution_plan_items": list(self.execution_plan_items),
            "contribution_hints": list(self.contribution_hints),
            "verification_hints": list(self.verification_hints),
            "duplicates": list(self.duplicates),
            "ignored": list(self.ignored),
            "issues": [item.to_dict() for item in self.issues],
            "proposal_digest": self.proposal_digest,
        }


_AUTHORITY_RANK = {
    "maintainer_explicit": 70,
    "maintainer_authored_material": 60,
    "formal_project_resource": 50,
    "member_self_statement": 40,
    "agent_report": 20,
    "development_evidence": 15,
    "supporting_only": 10,
    "handbook_non_authoritative": 0,
}


@dataclass(frozen=True)
class _SelectedFact:
    fact: WorkFact
    evidence: tuple[tuple[WorkFact, EvidenceNode], ...]


class CatalogAligner:
    def align(
        self,
        graph: SourceEvidenceGraph,
        snapshot: CatalogSnapshot,
        *,
        source_failures: tuple[Mapping[str, Any], ...] = (),
        fact_selections: Mapping[str, str] | None = None,
        target_selections: Mapping[str, str] | None = None,
    ) -> CatalogProposal:
        if graph.project_id != snapshot.project_id:
            raise ComposerContractError("catalog_alignment_project_mismatch")
        business_args = _empty_business_args(snapshot.catalog_revision)
        provenance: dict[str, tuple[dict[str, Any], ...]] = {}
        plans: list[dict[str, Any]] = []
        contributions: list[dict[str, Any]] = []
        verifications: list[dict[str, Any]] = []
        duplicates: list[dict[str, Any]] = []
        ignored: list[dict[str, Any]] = [
            item.to_dict() for item in graph.excluded_facts
        ]
        issues: list[AlignmentIssue] = []

        for failure in source_failures:
            handle_id = str(failure.get("handle_id", "unknown"))
            reason = str(failure.get("reason", "source_resolution_failed"))
            issues.append(
                AlignmentIssue.create(
                    decision_class="blocking_authority_fact",
                    code="source_resolution_failed",
                    subject_key="source:" + handle_id,
                    question=(
                        f"来源 {handle_id} 无法按授权围栏读取（{reason}）。"
                        "请移除、重新授权或提供替代来源。"
                    ),
                    options=(
                        AlignmentOption(
                            stable_id("source_action", handle_id + ":retry"),
                            "重新复核该来源",
                            "retry",
                        ),
                        AlignmentOption(
                            stable_id("source_action", handle_id + ":remove"),
                            "从本次编排移除",
                            "remove",
                        ),
                    ),
                    resolution_path="source_action:" + handle_id,
                )
            )

        selected, conflict_issues, lower_authority = _select_facts(
            graph.iter_facts(), fact_selections=fact_selections or {}
        )
        issues.extend(conflict_issues)
        ignored.extend(lower_authority)

        ref_to_client: dict[tuple[str, str], str] = {}
        for selected_fact in selected:
            fact = selected_fact.fact
            if fact.fact_kind in {"workstream", "feature", "work_package"}:
                reference = fact.target_ref or _fact_subject_key(fact)
                ref_to_client[(fact.object_kind, reference)] = stable_id(
                    fact.object_kind, _fact_subject_key(fact)
                )

        for selected_fact in selected:
            fact = selected_fact.fact
            evidence = selected_fact.evidence
            if fact.fact_kind == "execution_plan":
                plans.append(
                    _non_catalog_item(fact, evidence, "execution_plan")
                )
                continue
            if fact.fact_kind == "contribution_hint":
                contributions.append(
                    _non_catalog_item(fact, evidence, "contribution_hint")
                )
                continue
            if fact.fact_kind == "verification_hint":
                verifications.append(
                    _non_catalog_item(fact, evidence, "verification_hint")
                )
                continue
            if fact.fact_kind in {"uncertainty", "conflict"}:
                issues.append(
                    AlignmentIssue.create(
                        decision_class=(
                            "blocking_authority_fact"
                            if fact.fact_kind == "conflict"
                            else "deferrable"
                        ),
                        code="source_" + fact.fact_kind,
                        subject_key=_fact_subject_key(fact),
                        question=str(
                            fact.fields.get("goal_and_boundary")
                            or fact.fields.get("title")
                            or "来源中存在尚未闭合的工作事实。"
                        ),
                        affected_fact_ids=(fact.fact_id,),
                    )
                )
                continue

            matches = _find_existing(snapshot, fact)
            target_selection = (target_selections or {}).get(fact.fact_id, "")
            if target_selection and len(matches) > 1:
                matches = [
                    item
                    for item in matches
                    if _object_id(item[0], item[1]) == target_selection
                ]
                if not matches:
                    raise ComposerContractError(
                        "catalog_alignment_selected_target_stale:" + fact.fact_id
                    )
            if len(matches) > 1:
                issues.append(
                    AlignmentIssue.create(
                        decision_class="blocking_authority_fact",
                        code="catalog_alignment_ambiguous",
                        subject_key=_fact_subject_key(fact),
                        question="该工作事实同时匹配多个现有 Catalog 对象，请选择目标。",
                        options=tuple(
                            AlignmentOption(
                                stable_id(
                                    "alignment_option",
                                    f"{kind}:{_object_id(kind, item)}",
                                ),
                                str(item.get("title", _object_id(kind, item))),
                                _object_id(kind, item),
                            )
                            for kind, item in matches
                        ),
                        resolution_path="alignment_target:" + fact.fact_id,
                        affected_fact_ids=(fact.fact_id,),
                    )
                )
                continue

            if fact.fact_kind == "catalog_update" and not matches:
                issues.append(
                    AlignmentIssue.create(
                        decision_class="blocking_authority_fact",
                        code="catalog_update_target_missing",
                        subject_key=_fact_subject_key(fact),
                        question="更新事实没有匹配到当前 Catalog 的 exact 目标。",
                        affected_fact_ids=(fact.fact_id,),
                    )
                )
                continue

            if matches:
                existing_kind, existing = matches[0]
                operation = _compile_update(
                    snapshot,
                    fact,
                    existing_kind,
                    existing,
                )
                if operation is None:
                    duplicates.append(
                        {
                            "fact_id": fact.fact_id,
                            "object_kind": existing_kind,
                            "object_id": _object_id(existing_kind, existing),
                            "reason": "already_aligned",
                        }
                    )
                    continue
                array_name, item = operation
                operation_key = _operation_key(array_name, item)
                business_args[array_name].append(item)
                provenance[operation_key] = tuple(
                    _provenance(source_fact, source_node)
                    for source_fact, source_node in evidence
                )
                continue

            if fact.fact_kind == "catalog_update":
                continue
            if fact.object_kind == "work_package" and not _promotable_work_package(
                fact
            ):
                plans.append(
                    {
                        **_non_catalog_item(fact, evidence, "execution_plan"),
                        "reason": "work_package_promotion_gate_not_met",
                    }
                )
                ignored.append(
                    {
                        "fact_id": fact.fact_id,
                        "reason": "kept_in_execution_plan",
                    }
                )
                continue

            array_name, item, missing = _compile_create(fact, ref_to_client)
            index = len(business_args[array_name])
            business_args[array_name].append(item)
            operation_key = _operation_key(array_name, item)
            provenance[operation_key] = tuple(
                _provenance(source_fact, source_node)
                for source_fact, source_node in evidence
            )
            for field in missing:
                path = f"{array_name}.{index}.{field}"
                issues.append(
                    AlignmentIssue.create(
                        decision_class="blocking_authority_fact",
                        code="catalog_required_fact_missing",
                        subject_key=_fact_subject_key(fact) + ":" + field,
                        question=_missing_fact_question(fact.object_kind, field),
                        resolution_path=path,
                        affected_fact_ids=(fact.fact_id,),
                    )
                )

        if not snapshot.can_manage_catalog:
            issues.append(
                AlignmentIssue.create(
                    decision_class="blocking_authority_fact",
                    code="catalog_manage_permission_required",
                    subject_key="project:" + snapshot.project_id,
                    question="当前身份可以预览方案，但无权提交公共 Catalog。",
                )
            )

        selector_digest = sha256_text(canonical_json(snapshot.exact_catalog_selector))
        material = {
            "project_id": snapshot.project_id,
            "revision": snapshot.catalog_revision,
            "business_args": business_args,
            "provenance": provenance,
            "plans": plans,
            "contributions": contributions,
            "verifications": verifications,
            "duplicates": duplicates,
            "ignored": ignored,
            "issues": [item.to_dict() for item in issues],
        }
        return CatalogProposal(
            CATALOG_PROPOSAL_SCHEMA,
            snapshot.project_id,
            snapshot.catalog_revision,
            selector_digest,
            business_args,
            provenance,
            tuple(plans),
            tuple(contributions),
            tuple(verifications),
            tuple(duplicates),
            tuple(ignored),
            tuple(_dedupe_issues(issues)),
            stable_id("catalog_proposal", canonical_json(material)),
        )


def _select_facts(
    facts: tuple[tuple[WorkFact, EvidenceNode], ...],
    *,
    fact_selections: Mapping[str, str],
) -> tuple[
    list[_SelectedFact],
    list[AlignmentIssue],
    list[dict[str, Any]],
]:
    groups: dict[str, list[tuple[WorkFact, EvidenceNode]]] = {}
    for fact, node in facts:
        groups.setdefault(_fact_subject_key(fact), []).append((fact, node))
    selected: list[_SelectedFact] = []
    issues: list[AlignmentIssue] = []
    ignored: list[dict[str, Any]] = []
    for subject, group in sorted(groups.items()):
        ordered = sorted(
            group,
            key=lambda item: (
                _AUTHORITY_RANK[item[0].authority_class],
                {"high": 3, "medium": 2, "low": 1}[item[0].confidence],
                item[0].fact_id,
            ),
            reverse=True,
        )
        winner = ordered[0]
        same_rank_conflicts = [
            item
            for item in ordered[1:]
            if _AUTHORITY_RANK[item[0].authority_class]
            == _AUTHORITY_RANK[winner[0].authority_class]
            and _fields_conflict(winner[0].fields, item[0].fields)
        ]
        if same_rank_conflicts:
            selected_fact_id = str(fact_selections.get(subject, ""))
            if selected_fact_id:
                selected_item = next(
                    (
                        item
                        for item in [winner, *same_rank_conflicts]
                        if item[0].fact_id == selected_fact_id
                    ),
                    None,
                )
                if selected_item is None:
                    raise ComposerContractError(
                        "catalog_alignment_selected_fact_stale:" + subject
                    )
                compatible = [selected_item]
                merged_fields = dict(selected_item[0].fields)
                merged_signals = set(selected_item[0].promotion_signals)
                for item in ordered:
                    if item[0].fact_id == selected_fact_id:
                        continue
                    if _fields_conflict(merged_fields, item[0].fields):
                        ignored.append(
                            {
                                "fact_id": item[0].fact_id,
                                "reason": "user_resolved_equal_authority_conflict",
                                "selected_fact_id": selected_fact_id,
                            }
                        )
                        continue
                    merged_fields.update(
                        {
                            key: value
                            for key, value in item[0].fields.items()
                            if key not in merged_fields
                        }
                    )
                    merged_signals.update(item[0].promotion_signals)
                    compatible.append(item)
                selected.append(
                    _merged_selected_fact(
                        selected_item,
                        compatible,
                        merged_fields,
                        merged_signals,
                    )
                )
                continue
            options = tuple(
                AlignmentOption(
                    stable_id("fact_option", item[0].fact_id),
                    str(item[0].fields.get("title") or item[0].fact_id),
                    item[0].fact_id,
                )
                for item in [winner, *same_rank_conflicts]
            )
            issues.append(
                AlignmentIssue.create(
                    decision_class="blocking_authority_fact",
                    code="equal_authority_fact_conflict",
                    subject_key=subject,
                    question="同等权威来源对同一工作事实存在冲突，请选择或修正。",
                    options=options,
                    resolution_path="fact_selection:" + subject,
                    affected_fact_ids=tuple(item[0].fact_id for item in [winner, *same_rank_conflicts]),
                )
            )
            continue
        compatible = [winner]
        merged_fields = dict(winner[0].fields)
        merged_signals = set(winner[0].promotion_signals)
        for item in ordered[1:]:
            if _fields_conflict(merged_fields, item[0].fields):
                ignored.append(
                    {
                        "fact_id": item[0].fact_id,
                        "reason": "lower_authority_fact",
                        "selected_fact_id": winner[0].fact_id,
                    }
                )
                continue
            merged_fields.update(
                {
                    key: value
                    for key, value in item[0].fields.items()
                    if key not in merged_fields
                }
            )
            merged_signals.update(item[0].promotion_signals)
            compatible.append(item)
        selected.append(
            _merged_selected_fact(
                winner,
                compatible,
                merged_fields,
                merged_signals,
            )
        )
    return selected, issues, ignored


def _find_existing(
    snapshot: CatalogSnapshot,
    fact: WorkFact,
) -> list[tuple[str, dict[str, Any]]]:
    collections = {
        "workstream": snapshot.workstreams,
        "feature": snapshot.features,
        "work_package": snapshot.work_packages,
    }
    kinds: Iterable[str] = (
        (fact.object_kind,) if fact.object_kind else collections.keys()
    )
    matches: list[tuple[str, dict[str, Any]]] = []
    for kind in kinds:
        for raw in collections[kind]:
            item = dict(raw)
            object_id = _object_id(kind, item)
            if fact.target_ref and fact.target_ref == object_id:
                return [(kind, item)]
            title = str(fact.fields.get("title", ""))
            goal = str(fact.fields.get("goal_and_boundary", ""))
            names = [str(item.get("title", "")), *[str(value) for value in item.get("aliases", [])]]
            title_match = bool(
                title and any(_normalized_text(title) == _normalized_text(name) for name in names)
            )
            goal_match = bool(
                goal
                and item.get("goal_and_boundary")
                and _normalized_text(goal)
                == _normalized_text(str(item["goal_and_boundary"]))
            )
            if title_match or goal_match:
                matches.append((kind, item))
    return matches


def _compile_create(
    fact: WorkFact,
    ref_to_client: Mapping[tuple[str, str], str],
) -> tuple[str, dict[str, Any], tuple[str, ...]]:
    kind = fact.object_kind
    array_name = {
        "workstream": "workstream_creates",
        "feature": "feature_creates",
        "work_package": "work_package_creates",
    }[kind]
    reference = fact.target_ref or _fact_subject_key(fact)
    item = dict(fact.fields)
    item["client_ref"] = ref_to_client[(kind, reference)]
    if kind == "feature":
        parent = fact.parent_ref or str(item.get("workstream_ref", ""))
        if parent:
            item["workstream_ref"] = ref_to_client.get(
                ("workstream", parent), parent
            )
    elif kind == "work_package":
        parent = fact.parent_ref or str(item.get("parent_feature_ref", ""))
        if parent:
            item["parent_feature_ref"] = ref_to_client.get(
                ("feature", parent), parent
            )
    for field, ref_kind in (
        ("dependency_feature_refs", "feature"),
        ("dependency_work_package_refs", "work_package"),
    ):
        if field in item:
            item[field] = [
                ref_to_client.get((ref_kind, str(value)), str(value))
                for value in item[field]
            ]
    required = {
        "workstream": ("title", "goal_and_boundary"),
        "feature": ("title", "goal_and_boundary"),
        "work_package": (
            "title",
            "goal_and_boundary",
            "parent_feature_ref",
            "primary_owner_user_id",
        ),
    }[kind]
    missing = tuple(
        field for field in required if not _has_business_value(item.get(field))
    )
    for field in missing:
        item.setdefault(field, "")
    return array_name, utf8_safe_json_value(item), missing


def _compile_update(
    snapshot: CatalogSnapshot,
    fact: WorkFact,
    kind: str,
    existing: Mapping[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    fields = {
        key: value
        for key, value in fact.fields.items()
        if key not in {"workstream_ref", "parent_feature_ref"}
        and not _business_values_equal(
            value, _existing_field_value(existing, key)
        )
    }
    if not fields:
        return None
    if kind == "workstream":
        return "workstream_updates", {
            "workstream_id": str(existing["workstream_id"]),
            **fields,
        }
    object_id = _object_id(kind, existing)
    selector = snapshot.target_selectors.get(object_id)
    if selector is None:
        raise ComposerContractError(
            "catalog_alignment_exact_target_selector_missing:" + object_id
        )
    return (
        "feature_updates" if kind == "feature" else "work_package_updates",
        {"submission_target_selector": dict(selector), **fields},
    )


def _existing_field_value(existing: Mapping[str, Any], field: str) -> Any:
    translations = {
        "dependency_feature_refs": "dependency_feature_ids",
        "dependency_work_package_refs": "dependency_work_package_ids",
    }
    return existing.get(translations.get(field, field))


def _business_values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, list) and isinstance(right, list):
        return sorted(canonical_json(item) for item in left) == sorted(
            canonical_json(item) for item in right
        )
    return canonical_json(left) == canonical_json(right)


def _promotable_work_package(fact: WorkFact) -> bool:
    signals = set(fact.promotion_signals)
    return bool(
        "independent_delivery_boundary" in signals
        and signals.intersection(
            {
                "cross_person_responsibility",
                "external_dependency",
                "independent_acceptance",
                "exceeds_parent_scope",
            }
        )
    )


def _non_catalog_item(
    fact: WorkFact,
    evidence: tuple[tuple[WorkFact, EvidenceNode], ...],
    item_kind: str,
) -> dict[str, Any]:
    return {
        "item_kind": item_kind,
        "fact_id": fact.fact_id,
        "object_kind": fact.object_kind,
        "target_ref": fact.target_ref,
        "parent_ref": fact.parent_ref,
        "fields": utf8_safe_json_value(fact.fields),
        "evidence": [
            _provenance(source_fact, source_node)
            for source_fact, source_node in evidence
        ],
    }


def _provenance(fact: WorkFact, node: EvidenceNode) -> dict[str, Any]:
    return {
        "fact_id": fact.fact_id,
        "evidence_id": node.evidence_id,
        "source_handle_id": node.source_handle_id,
        "source_receipt_id": node.source_receipt_id,
        "evidence_range_refs": list(fact.evidence_range_refs),
        "authority_class": fact.authority_class,
        "actor_user_id": fact.actor_user_id,
    }


def _empty_business_args(revision: int) -> dict[str, Any]:
    return {
        "expected_catalog_revision": revision,
        "workstream_creates": [],
        "workstream_updates": [],
        "feature_creates": [],
        "feature_updates": [],
        "work_package_creates": [],
        "work_package_updates": [],
        "proposal_acceptances": [],
        "proposal_rejections": [],
    }


def _operation_key(array_name: str, item: Mapping[str, Any]) -> str:
    return stable_id(
        "catalog_operation", canonical_json({"array": array_name, "item": item})
    )


def _fact_subject_key(fact: WorkFact) -> str:
    target = fact.target_ref or str(fact.fields.get("title", ""))
    return ":".join(
        (
            fact.fact_kind,
            fact.object_kind,
            _normalized_text(target),
            _normalized_text(fact.parent_ref),
        )
    )


def _object_id(kind: str, item: Mapping[str, Any]) -> str:
    return str(item[f"{kind}_id"])


def _normalized_text(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value).casefold())


def _has_business_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None


def _missing_fact_question(kind: str, field: str) -> str:
    labels = {
        "title": "标题",
        "goal_and_boundary": "目标与边界",
        "parent_feature_ref": "所属 Feature",
        "primary_owner_user_id": "primary owner",
    }
    return f"请确认该 {kind} 的{labels.get(field, field)}。"


def _dedupe_issues(issues: list[AlignmentIssue]) -> list[AlignmentIssue]:
    result: list[AlignmentIssue] = []
    seen: set[str] = set()
    for issue in issues:
        if issue.issue_id in seen:
            continue
        seen.add(issue.issue_id)
        result.append(issue)
    return result


def _fields_conflict(
    selected: Mapping[str, Any], incoming: Mapping[str, Any]
) -> bool:
    return any(
        not _business_values_equal(selected[key], incoming[key])
        for key in set(selected).intersection(incoming)
    )


def _merged_selected_fact(
    primary: tuple[WorkFact, EvidenceNode],
    evidence: list[tuple[WorkFact, EvidenceNode]],
    fields: Mapping[str, Any],
    promotion_signals: set[str],
) -> _SelectedFact:
    fact = primary[0]
    if len(evidence) > 1:
        fact = replace(
            fact,
            fact_id=stable_id(
                "aligned_fact",
                canonical_json(
                    {
                        "fact_ids": sorted(item[0].fact_id for item in evidence),
                        "fields": fields,
                        "promotion_signals": sorted(promotion_signals),
                    }
                ),
            ),
            fields=utf8_safe_json_value(dict(fields)),
            promotion_signals=tuple(sorted(promotion_signals)),
        )
    return _SelectedFact(fact=fact, evidence=tuple(evidence))


__all__ = [
    "AlignmentIssue",
    "AlignmentOption",
    "CatalogAligner",
    "CatalogProposal",
]
