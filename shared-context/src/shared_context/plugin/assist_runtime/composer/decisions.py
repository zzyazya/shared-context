from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from ....contracts.utils import stable_id, utf8_safe_json_value
from .alignment import AlignmentIssue, AlignmentOption
from .contracts import ComposerContractError, DecisionAnswer, canonical_json


@dataclass(frozen=True)
class DecisionItem:
    decision_id: str
    decision_class: str
    code: str
    question: str
    subject_keys: tuple[str, ...]
    options: tuple[AlignmentOption, ...]
    default_value: str
    resolution_paths: tuple[str, ...]
    affected_fact_ids: tuple[str, ...]
    blocking: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "decision_class": self.decision_class,
            "code": self.code,
            "question": self.question,
            "subject_keys": list(self.subject_keys),
            "options": [item.to_dict() for item in self.options],
            "default_value": self.default_value,
            "resolution_paths": list(self.resolution_paths),
            "affected_fact_ids": list(self.affected_fact_ids),
            "blocking": self.blocking,
        }


@dataclass(frozen=True)
class ResolutionDirectives:
    path_values: dict[str, str] = field(default_factory=dict)
    fact_selections: dict[str, str] = field(default_factory=dict)
    target_selections: dict[str, str] = field(default_factory=dict)
    excluded_handle_ids: frozenset[str] = frozenset()
    retried_handle_ids: frozenset[str] = frozenset()
    deferred_decision_ids: frozenset[str] = frozenset()
    answered_decision_ids: frozenset[str] = frozenset()


class DecisionCompressor:
    def compress(
        self,
        issues: tuple[AlignmentIssue, ...],
        *,
        resolutions: ResolutionDirectives | None = None,
    ) -> tuple[DecisionItem, ...]:
        resolved = resolutions or ResolutionDirectives()
        groups: dict[str, list[AlignmentIssue]] = {}
        for issue in issues:
            if issue.decision_class == "evidence_sufficient":
                continue
            if _issue_is_resolved(issue, resolved):
                continue
            groups.setdefault(_compression_key(issue), []).append(issue)

        result: list[DecisionItem] = []
        for _, group in sorted(groups.items()):
            classes = {item.decision_class for item in group}
            codes = {item.code for item in group}
            option_sets = {
                canonical_json([option.to_dict() for option in item.options])
                for item in group
            }
            default_values = {item.default_value for item in group}
            if len(classes) != 1 or len(codes) != 1:
                raise ComposerContractError("decision_compression_group_invalid")
            if len(option_sets) != 1 or len(default_values) != 1:
                for issue in group:
                    result.append(_decision_from_issues((issue,)))
                continue
            result.append(_decision_from_issues(tuple(group)))
        return tuple(result)

    def interpret_answers(
        self,
        previous_queue: tuple[DecisionItem, ...],
        answers: tuple[DecisionAnswer, ...],
    ) -> ResolutionDirectives:
        decisions = {item.decision_id: item for item in previous_queue}
        path_values: dict[str, str] = {}
        fact_selections: dict[str, str] = {}
        target_selections: dict[str, str] = {}
        excluded: set[str] = set()
        retried: set[str] = set()
        deferred: set[str] = set()
        answered: set[str] = set()
        for answer in answers:
            decision = decisions.get(answer.decision_id)
            if decision is None:
                raise ComposerContractError("composition_decision_answer_stale")
            if answer.answer_kind == "defer":
                if decision.blocking:
                    raise ComposerContractError(
                        "composition_blocking_decision_cannot_defer"
                    )
                deferred.add(decision.decision_id)
                answered.add(decision.decision_id)
                continue
            value = _answer_value(decision, answer)
            for path in decision.resolution_paths:
                if path.startswith("fact_selection:"):
                    fact_selections[path.removeprefix("fact_selection:")] = value
                elif path.startswith("alignment_target:"):
                    target_selections[path.removeprefix("alignment_target:")] = value
                elif path.startswith("source_action:"):
                    handle_id = path.removeprefix("source_action:")
                    if value == "remove":
                        excluded.add(handle_id)
                    elif value == "retry":
                        retried.add(handle_id)
                    else:
                        raise ComposerContractError(
                            "composition_source_action_invalid"
                        )
                elif path:
                    path_values[path] = value
            answered.add(decision.decision_id)
        return ResolutionDirectives(
            path_values=path_values,
            fact_selections=fact_selections,
            target_selections=target_selections,
            excluded_handle_ids=frozenset(excluded),
            retried_handle_ids=frozenset(retried),
            deferred_decision_ids=frozenset(deferred),
            answered_decision_ids=frozenset(answered),
        )

    def apply_business_resolutions(
        self,
        business_args: Mapping[str, Any],
        resolutions: ResolutionDirectives,
    ) -> dict[str, Any]:
        result = utf8_safe_json_value(dict(business_args))
        for path, value in sorted(resolutions.path_values.items()):
            _set_business_path(result, path, value)
        return result


def decision_queue_from_dicts(
    values: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
) -> tuple[DecisionItem, ...]:
    result: list[DecisionItem] = []
    for raw in values:
        expected = {
            "decision_id",
            "decision_class",
            "code",
            "question",
            "subject_keys",
            "options",
            "default_value",
            "resolution_paths",
            "affected_fact_ids",
            "blocking",
        }
        if set(raw) != expected:
            raise ComposerContractError("stored_decision_queue_fields_invalid")
        options: list[AlignmentOption] = []
        for option in raw["options"]:
            if not isinstance(option, Mapping) or set(option) != {
                "option_id",
                "label",
                "value",
            }:
                raise ComposerContractError("stored_decision_option_invalid")
            options.append(
                AlignmentOption(
                    str(option["option_id"]),
                    str(option["label"]),
                    str(option["value"]),
                )
            )
        result.append(
            DecisionItem(
                decision_id=str(raw["decision_id"]),
                decision_class=str(raw["decision_class"]),
                code=str(raw["code"]),
                question=str(raw["question"]),
                subject_keys=tuple(str(item) for item in raw["subject_keys"]),
                options=tuple(options),
                default_value=str(raw["default_value"]),
                resolution_paths=tuple(
                    str(item) for item in raw["resolution_paths"]
                ),
                affected_fact_ids=tuple(
                    str(item) for item in raw["affected_fact_ids"]
                ),
                blocking=bool(raw["blocking"]),
            )
        )
    return tuple(result)


def _decision_from_issues(issues: tuple[AlignmentIssue, ...]) -> DecisionItem:
    first = issues[0]
    subjects = tuple(sorted({item.subject_key for item in issues}))
    paths = tuple(
        sorted({item.resolution_path for item in issues if item.resolution_path})
    )
    facts = tuple(
        sorted({fact for item in issues for fact in item.affected_fact_ids})
    )
    material = {
        "issue_ids": sorted(item.issue_id for item in issues),
        "class": first.decision_class,
        "code": first.code,
        "paths": paths,
    }
    question = first.question
    if len(issues) > 1:
        if first.code == "catalog_required_fact_missing":
            question = f"请一次确认这 {len(issues)} 个对象所缺的同类 Catalog 事实。"
        elif first.code == "source_resolution_failed":
            question = f"有 {len(issues)} 个来源无法复核；请选择统一重试或移除。"
    return DecisionItem(
        decision_id=stable_id("composition_decision", canonical_json(material)),
        decision_class=first.decision_class,
        code=first.code,
        question=question,
        subject_keys=subjects,
        options=first.options,
        default_value=first.default_value,
        resolution_paths=paths,
        affected_fact_ids=facts,
        blocking=first.decision_class == "blocking_authority_fact",
    )


def _compression_key(issue: AlignmentIssue) -> str:
    if issue.code == "catalog_required_fact_missing" and issue.resolution_path:
        return issue.code + ":" + issue.resolution_path.rsplit(".", 1)[-1]
    if issue.code == "source_resolution_failed":
        return issue.code
    return issue.code + ":" + issue.subject_key


def _issue_is_resolved(
    issue: AlignmentIssue,
    resolutions: ResolutionDirectives,
) -> bool:
    path = issue.resolution_path
    if not path:
        return False
    if path.startswith("fact_selection:"):
        return path.removeprefix("fact_selection:") in resolutions.fact_selections
    if path.startswith("alignment_target:"):
        return path.removeprefix("alignment_target:") in resolutions.target_selections
    if path.startswith("source_action:"):
        handle_id = path.removeprefix("source_action:")
        return handle_id in resolutions.excluded_handle_ids
    return path in resolutions.path_values


def _answer_value(decision: DecisionItem, answer: DecisionAnswer) -> str:
    if answer.answer_kind == "accept_default":
        if not decision.default_value:
            raise ComposerContractError("composition_decision_default_missing")
        return decision.default_value
    if answer.answer_kind == "provide_value":
        return answer.value
    if answer.answer_kind == "select_options":
        if len(answer.selected_option_ids) != 1:
            raise ComposerContractError(
                "composition_decision_single_option_required"
            )
        options = {item.option_id: item.value for item in decision.options}
        selected = options.get(answer.selected_option_ids[0])
        if selected is None:
            raise ComposerContractError("composition_decision_option_invalid")
        return selected
    raise ComposerContractError("composition_decision_answer_kind_invalid")


def _set_business_path(result: dict[str, Any], path: str, value: str) -> None:
    parts = path.split(".")
    if len(parts) != 3:
        raise ComposerContractError("composition_business_resolution_path_invalid")
    array_name, index_text, field_name = parts
    arrays = {
        "workstream_creates",
        "workstream_updates",
        "feature_creates",
        "feature_updates",
        "work_package_creates",
        "work_package_updates",
    }
    if array_name not in arrays or not index_text.isdigit() or not field_name:
        raise ComposerContractError("composition_business_resolution_path_invalid")
    values = result.get(array_name)
    index = int(index_text)
    if not isinstance(values, list) or not 0 <= index < len(values):
        raise ComposerContractError("composition_business_resolution_path_stale")
    item = values[index]
    if not isinstance(item, dict) or field_name not in item:
        raise ComposerContractError("composition_business_resolution_field_stale")
    item[field_name] = value


__all__ = [
    "DecisionCompressor",
    "DecisionItem",
    "ResolutionDirectives",
    "decision_queue_from_dicts",
]
