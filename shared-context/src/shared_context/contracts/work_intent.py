from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Mapping
from urllib.parse import urlsplit

from .identity import USER_ID_PATTERN
from .selectors import validate_exact_resource_selector
from .text_quality import require_clean_canonical_text
from .work_media import normalize_media


WORK_INTENT_TYPES = (
    "bug_diagnosis",
    "experience_optimization",
    "new_feature_design",
    "feasibility_validation",
)
WORK_INTENT_STATUSES = (
    "intent_structured",
    "handed_off",
)
WORK_INTENT_EVIDENCE_STATUSES = (
    "confirmed",
    "demo_observed",
    "ai_hypothesis",
    "inferred",
    "open_question",
)
WORK_INTENT_RECIPIENT_KINDS = ("user", "display_name")
WORK_INTENT_ATTACHMENT_ROLES = ("screenshot", "error_log", "fix_diff", "test_report", "image", "video")
WORK_INTENT_LINK_KINDS = ("document", "image", "video")
WORK_INTENT_SECTION_KEYS = {
    "bug_diagnosis": (
        "reproduction", "actual_behavior", "expected_behavior", "impact", "checks_tried",
    ),
    "experience_optimization": (
        "baseline", "target_behavior", "preserve", "non_goals", "comparison",
    ),
    "new_feature_design": (
        "player_scenarios", "player_flow", "states_and_rules", "exceptions",
        "presentation", "content_and_configuration", "phase_scope",
    ),
    "feasibility_validation": (
        "test_hypothesis", "experiments", "results", "constraints", "risks",
    ),
}
WORK_INTENT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$"
WORK_INTENT_MAX_BYTES = 64_000
WORK_HANDOFF_FIELDS = frozenset(
    {"handoff_id", "intent_id", "intent_revision", "workspace_id", "intent", "recipients"}
)


def work_intent_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(WORK_INTENT_ID_PATTERN, value):
        raise ValueError("work_intent_id_invalid")
    return value


def work_handoff_display_name(value: Any) -> str:
    return unicodedata.normalize("NFKC", _text(value, 160)).casefold()


def normalize_work_intent_payload(
    value: Mapping[str, Any],
    *,
    owner_user_id: str,
    workspace_id: str = "",
) -> dict[str, Any]:
    """Normalize the agent-facing Work Intent payload before persistence.

    The payload is intentionally compact and typed by problem shape.  Raw
    transcript text is not a field of the durable object.  Source references
    and exact artifact selectors are retained as opaque references.
    """

    intent_type = str(value.get("intent_type", "")).strip()
    if intent_type not in WORK_INTENT_TYPES:
        raise ValueError("work_intent_type_invalid")
    allowed = {
        "owner_user_id", "workspace_id", "intent_type", "title", "problem", "goal",
        "confirmed_facts", "demo_observations", "ai_hypotheses", "open_questions",
        "acceptance_criteria", "next_action", "autonomy_decisions", "scope_summary",
        "technical_boundary", "artifacts", "source_refs", "sections", "inferences",
        "external_links", "media",
    }
    if set(value) - allowed:
        raise ValueError("work_intent_unknown_fields")
    title = _text(value.get("title"), 240)
    problem = _text(value.get("problem"), 4000)
    goal = _text(value.get("goal"), 4000)
    if not title or not problem or not goal:
        raise ValueError("work_intent_title_problem_goal_required")
    links = _external_links(value.get("external_links", []))
    media = normalize_media(value.get("media", []))
    return {
        "owner_user_id": owner_user_id,
        "workspace_id": workspace_id,
        "intent_type": intent_type,
        "title": title,
        "problem": problem,
        "goal": goal,
        "confirmed_facts": _evidence_list(value.get("confirmed_facts", []), "confirmed"),
        "demo_observations": _evidence_list(
            value.get("demo_observations", []), "demo_observed"
        ),
        "ai_hypotheses": _evidence_list(
            value.get("ai_hypotheses", []), "ai_hypothesis"
        ),
        "inferences": _evidence_list(value.get("inferences", []), "inferred"),
        "sections": _sections(value.get("sections", []), intent_type),
        "open_questions": _text_list(value.get("open_questions", []), 20, 1000),
        "acceptance_criteria": _text_list(
            value.get("acceptance_criteria", []),
            30,
            1200,
        ),
        "next_action": _text(value.get("next_action"), 1600),
        "autonomy_decisions": _text_list(
            value.get("autonomy_decisions", []),
            20,
            800,
        ),
        "scope_summary": _text(value.get("scope_summary"), 2000),
        "technical_boundary": _text(value.get("technical_boundary"), 3000),
        "artifacts": _artifact_list(value.get("artifacts", [])),
        "source_refs": _source_refs(value.get("source_refs", [])),
        **({"external_links": links} if links else {}),
        **({"media": media} if media else {}),
    }


def normalize_recipients(value: Any) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 16:
        raise ValueError("work_intent_recipients_array_required")
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"kind", "ref"}:
            raise ValueError("work_intent_recipient_object_required")
        kind = str(item.get("kind", "")).strip()
        ref = _text(item.get("ref"), 160)
        if kind not in WORK_INTENT_RECIPIENT_KINDS or not ref:
            raise ValueError("work_intent_recipient_invalid")
        if kind == "user" and not USER_ID_PATTERN.fullmatch(ref):
            raise ValueError("work_intent_recipient_user_id_invalid")
        identity = (kind, ref)
        if identity not in seen:
            seen.add(identity)
            result.append({"kind": kind, "ref": ref})
    return result


def _evidence_list(
    value: Any,
    expected_status: str = "",
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > 40:
        raise ValueError("work_intent_evidence_array_required")
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) - {
            "text", "status", "source_refs", "confidence", "basis", "verification"
        }:
            raise ValueError("work_intent_evidence_item_invalid")
        text = _text(item.get("text"), 2000)
        status = _text(item.get("status"), 32)
        if not text or status not in WORK_INTENT_EVIDENCE_STATUSES:
            raise ValueError("work_intent_evidence_item_invalid")
        if expected_status and status != expected_status:
            raise ValueError("work_intent_evidence_status_mismatch")
        basis = _text(item.get("basis"), 1200)
        verification = _text(item.get("verification"), 1200)
        if status == "ai_hypothesis" and (not basis or not verification):
            raise ValueError("work_intent_hypothesis_needs_basis_and_verification")
        result.append(
            {
                "text": text,
                "status": status,
                "source_refs": _source_refs(item.get("source_refs", [])),
                "confidence": _confidence(item.get("confidence", 0.0)),
                "basis": basis,
                "verification": verification,
            }
        )
    return result


def _sections(value: Any, intent_type: str) -> list[dict[str, Any]]:
    keys = WORK_INTENT_SECTION_KEYS[intent_type]
    if not isinstance(value, list) or len(value) > len(keys):
        raise ValueError("work_intent_sections_type_mismatch")
    sections = {}
    for section in value:
        if not isinstance(section, Mapping) or set(section) != {"kind", "items"}:
            raise ValueError("work_intent_section_invalid")
        kind = section["kind"]
        if not isinstance(kind, str) or kind not in keys or kind in sections:
            raise ValueError("work_intent_sections_type_mismatch")
        sections[kind] = {"kind": kind, "items": _evidence_list(section["items"])}
    return [sections[key] for key in keys if key in sections]


def _artifact_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > 12:
        raise ValueError("work_intent_artifacts_array_required")
    result = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) - {
            "exact_selector", "role", "observed_behavior", "requirement_status"
        }:
            raise ValueError("work_intent_artifact_object_required")
        selector = validate_exact_resource_selector(item.get("exact_selector", {}))
        if selector["plane"] != "artifact":
            raise ValueError("work_intent_artifact_selector_required")
        requirement_status = _text(item.get("requirement_status"), 40) or "pending_confirmation"
        if requirement_status not in {"pending_confirmation", "confirmed", "illustrative"}:
            raise ValueError("work_intent_artifact_requirement_status_invalid")
        result.append(
            {
                "exact_selector": selector,
                "role": _text(item.get("role"), 120),
                "observed_behavior": _text(item.get("observed_behavior"), 1600),
                "requirement_status": requirement_status,
            }
        )
    return result


def _source_refs(value: Any) -> list[str]:
    refs = _text_list(value, 24, 200)
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", ref) for ref in refs):
        raise ValueError("work_intent_opaque_source_ref_required")
    return refs


def _external_links(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > 12:
        raise ValueError("work_intent_external_links_invalid")
    links = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping) or set(item) - {"url", "kind", "title"}:
            raise ValueError("work_intent_external_link_invalid")
        url = item.get("url")
        kind = item.get("kind")
        if (
            not isinstance(url, str) or not 1 <= len(url) <= 4096
            or kind not in WORK_INTENT_LINK_KINDS
            or re.search(r'[\s\x00-\x1f\x7f\\<>"]', url)
        ):
            raise ValueError("work_intent_external_link_invalid")
        try:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
                raise ValueError
            parsed.port
        except ValueError:
            raise ValueError("work_intent_external_link_invalid") from None
        if url not in seen:
            seen.add(url)
            links.append({"url": url, "kind": kind, "title": _text(item.get("title"), 240)})
    return links


def _text_list(value: Any, limit: int, width: int) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError("work_intent_text_list_required")
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        text = _text(item, width)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _text(value: Any, width: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > width:
        raise ValueError("work_intent_text_invalid")
    require_clean_canonical_text(value, error_prefix="work_intent_text")
    return " ".join(value.split())


def _confidence(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError("work_intent_confidence_invalid")
    return number
