from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Mapping
from urllib.parse import urlsplit

from .change_bundle import normalize_change_bundle_summary
from .identity import IdentityError, USER_ID_PATTERN, validate_user_id
from .selectors import validate_exact_resource_selector
from .text_quality import require_clean_canonical_text
from .work_media import normalize_media


WORK_INTENT_TYPES = (
    "bug_diagnosis",
    "experience_optimization",
    "new_feature_design",
    "feasibility_validation",
    "general_intent",
)
WORK_INTENT_COLLABORATION_MODES = (
    "handoff",
    "quick_query",
    "collaborate",
    "notify",
)
AGENT_ACTIONABLE_COLLABORATION_MODES = frozenset(
    {"handoff", "quick_query", "collaborate"}
)
WORK_INTENT_REPLY_STATUSES = (
    "replied",
    "needs_followup",
    "resolved",
    "declined",
)
COLLABORATION_INBOUND_PREFIX = "[@shared-context 跨端协作指令]"
COLLABORATION_REPLY_PREFIX = "[@shared-context 跨端协作回传]"
QUICK_LAUNCH_PROMPT_PREFIX = "[@shared-context 场景快启]"
CLI_PERMISSION_MODES = ("default", "full_access")
COLLABORATION_CLI_PERMISSION_MODE_ENV = "SHARED_CONTEXT_COLLABORATION_CLI_PERMISSION_MODE"
FORBIDDEN_COLLABORATION_CLI_FLAGS = (
    "--ephemeral",
    "--no-session-persistence",
    "--ignore-user-config",
)


def normalize_cli_permission_mode(value: Any, *, default: str = "default") -> str:
    raw = str(value or "").strip().casefold()
    if not raw:
        return default if default in CLI_PERMISSION_MODES else "default"
    if raw in {"full", "full_access", "bypass", "yolo", "unrestricted", "all"}:
        return "full_access"
    if raw in {"default", "standard", "safe", "sandbox"}:
        return "default"
    raise ValueError(f"cli_permission_mode_invalid:{raw}")
OWNER_NOTIFY_PATH = "/owner/notify"
OWNER_LAUNCH_CLI_PATH = "/owner/collaboration/launch"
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
WORK_INTENT_RECIPIENT_KINDS = ("user", "display_name", "broadcast")
WORK_INTENT_MAX_RECIPIENTS = 128
WORK_INTENT_BROADCAST_TOKENS = frozenset(
    {
        "all",
        "@all",
        "everyone",
        "@everyone",
        "project_members",
        "所有人",
        "全体",
        "全部",
        "全员",
        "广播",
        "群发",
    }
)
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
    "general_intent": (
        "context", "instructions", "constraints", "expected_output", "notes",
    ),
}
WORK_INTENT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$"
WORK_INTENT_MAX_BYTES = 64_000
WORK_INTENT_REPLY_MAX_BYTES = 64_000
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
        "owner_user_id", "workspace_id", "intent_type", "title", "problem", "goal", "message",
        "confirmed_facts", "demo_observations", "ai_hypotheses", "open_questions",
        "acceptance_criteria", "next_action", "autonomy_decisions", "scope_summary",
        "technical_boundary", "artifacts", "source_refs", "sections", "inferences",
        "external_links", "media", "change_bundle", "collaboration_mode", "thread_id",
        "reply_to_handoff_id", "origin_session",
    }
    if set(value) - allowed:
        raise ValueError("work_intent_unknown_fields")
    title = _text(value.get("title"), 240)
    collaboration_mode = str(value.get("collaboration_mode") or "handoff").strip()
    if collaboration_mode not in WORK_INTENT_COLLABORATION_MODES:
        raise ValueError("work_intent_collaboration_mode_invalid")
    problem = _text(value.get("problem"), 4000)
    raw_goal = value.get("goal")
    if (not raw_goal or not str(raw_goal).strip()) and value.get("message"):
        raw_goal = value.get("message")
    if collaboration_mode == "notify":
        goal = _multiline_text(raw_goal, 12000)
    else:
        goal = _text(raw_goal, 4000)
    if intent_type == "general_intent" or collaboration_mode == "notify":
        if not title or not goal:
            raise ValueError("work_intent_title_and_goal_required")
    elif not title or not problem or not goal:
        raise ValueError("work_intent_title_problem_goal_required")
    thread_id = str(value.get("thread_id") or "").strip()
    if thread_id:
        work_intent_id(thread_id)
    reply_to_handoff_id = str(value.get("reply_to_handoff_id") or "").strip()
    if reply_to_handoff_id:
        work_intent_id(reply_to_handoff_id)
    origin_session = normalize_origin_session(value.get("origin_session"))
    next_action = _text(value.get("next_action"), 1600)
    if not next_action:
        if collaboration_mode == "notify":
            next_action = "阅读并确认"
        elif intent_type == "general_intent":
            next_action = _text(goal.replace("\n", " ")[:1600], 1600)
    links = _external_links(value.get("external_links", []))
    media = normalize_media(value.get("media", []))
    change_bundle = normalize_change_bundle_summary(value.get("change_bundle"))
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
        "next_action": next_action,
        "autonomy_decisions": _text_list(
            value.get("autonomy_decisions", []),
            20,
            800,
        ),
        "scope_summary": _text(value.get("scope_summary"), 2000),
        "technical_boundary": _text(value.get("technical_boundary"), 3000),
        "artifacts": _artifact_list(value.get("artifacts", [])),
        "source_refs": _source_refs(value.get("source_refs", [])),
        **({"collaboration_mode": collaboration_mode} if collaboration_mode != "handoff" else {}),
        **({"thread_id": thread_id} if thread_id else {}),
        **({"reply_to_handoff_id": reply_to_handoff_id} if reply_to_handoff_id else {}),
        **({"origin_session": origin_session} if origin_session else {}),
        **({"external_links": links} if links else {}),
        **({"media": media} if media else {}),
        **({"change_bundle": change_bundle} if change_bundle else {}),
    }


def normalize_recipients(value: Any) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > WORK_INTENT_MAX_RECIPIENTS:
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
        if kind == "user":
            try:
                ref = validate_user_id(ref)
            except IdentityError as exc:
                raise ValueError("work_intent_recipient_user_id_invalid") from exc
        if kind == "broadcast":
            if ref.casefold() not in WORK_INTENT_BROADCAST_TOKENS:
                raise ValueError("work_intent_recipient_broadcast_invalid")
            ref = "all"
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


def _multiline_text(value: Any, width: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > width:
        raise ValueError("work_intent_text_invalid")
    require_clean_canonical_text(value, error_prefix="work_intent_text")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in normalized.split("\n")]
    compact_lines: list[str] = []
    blank_run = 0
    for line in lines:
        if not line.strip():
            blank_run += 1
            if blank_run <= 1 and compact_lines:
                compact_lines.append("")
        else:
            blank_run = 0
            compact_lines.append(line)
    return "\n".join(compact_lines).strip()


def _confidence(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError("work_intent_confidence_invalid")
    return number


def normalize_origin_session(value: Any) -> dict[str, str]:
    """Validate compact, opaque session anchor metadata (never raw paths or chats)."""

    if not value:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("work_intent_origin_session_invalid")
    allowed = {"agent", "session_id", "workspace_id", "summary"}
    if set(value) - allowed:
        raise ValueError("work_intent_origin_session_invalid")
    agent = _text(value.get("agent"), 40).casefold()
    session_id = _text(value.get("session_id"), 200)
    workspace_id = _text(value.get("workspace_id"), 192)
    summary = _text(value.get("summary"), 600)
    if session_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", session_id):
        raise ValueError("work_intent_origin_session_id_invalid")
    out = {
        key: val
        for key, val in (
            ("agent", agent),
            ("session_id", session_id),
            ("workspace_id", workspace_id),
            ("summary", summary),
        )
        if val
    }
    return out


def normalize_work_reply_payload(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("work_intent_reply_invalid")
    allowed = {
        "reply_id",
        "handoff_id",
        "summary",
        "details",
        "status_hint",
        "execution_agent",
        "execution_mode",
        "remote_session_id",
        "audit_prompt_sha256",
        "external_links",
        "artifacts",
    }
    if set(value) - allowed:
        raise ValueError("work_intent_reply_unknown_fields")
    reply_id = work_intent_id(value.get("reply_id", ""))
    handoff_id = work_intent_id(value.get("handoff_id", ""))
    summary = _multiline_text(value.get("summary"), 2000)
    details = _multiline_text(value.get("details"), 16000)
    if not summary and not details:
        raise ValueError("work_intent_reply_content_required")
    if not summary:
        summary = details[:400]
    status_hint = str(value.get("status_hint") or "replied").strip()
    if status_hint not in WORK_INTENT_REPLY_STATUSES:
        raise ValueError("work_intent_reply_status_invalid")
    execution_agent = _text(value.get("execution_agent"), 40).casefold()
    execution_mode = _text(value.get("execution_mode"), 40).casefold()
    remote_session_id = _text(value.get("remote_session_id"), 200)
    if remote_session_id and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", remote_session_id):
        raise ValueError("work_intent_reply_session_id_invalid")
    audit_sha = _text(value.get("audit_prompt_sha256"), 64).casefold()
    if audit_sha and not re.fullmatch(r"[0-9a-f]{64}", audit_sha):
        raise ValueError("work_intent_reply_audit_sha_invalid")
    links = _external_links(value.get("external_links", []))
    artifacts = _artifact_list(value.get("artifacts", []))
    return {
        "reply_id": reply_id,
        "handoff_id": handoff_id,
        "summary": summary,
        "details": details,
        "status_hint": status_hint,
        **({"execution_agent": execution_agent} if execution_agent else {}),
        **({"execution_mode": execution_mode} if execution_mode else {}),
        **({"remote_session_id": remote_session_id} if remote_session_id else {}),
        **({"audit_prompt_sha256": audit_sha} if audit_sha else {}),
        **({"external_links": links} if links else {}),
        **({"artifacts": artifacts} if artifacts else {}),
    }


def format_human_readable_intent(intent: Mapping[str, Any]) -> str:
    """Render a clean, human-readable message/conclusion body without AI prefixes."""

    blocks: list[str] = []
    goal = str(intent.get("goal") or "").strip()
    problem = str(intent.get("problem") or "").strip()
    scope_summary = str(intent.get("scope_summary") or "").strip()
    next_action = str(intent.get("next_action") or "").strip()

    if problem and problem != goal:
        blocks.append(f"背景：\n{problem}")
    if goal:
        blocks.append(goal)
    if scope_summary and scope_summary not in {goal, problem}:
        blocks.append(f"涉及范围：{scope_summary}")

    facts = [
        str(item.get("text") or "").strip()
        for item in intent.get("confirmed_facts", [])
        if isinstance(item, Mapping) and str(item.get("text") or "").strip()
    ]
    if facts:
        blocks.append("要点：\n" + "\n".join(f"• {fact}" for fact in facts))

    questions = [str(item).strip() for item in intent.get("open_questions", []) if str(item).strip()]
    if questions:
        blocks.append("待确认：\n" + "\n".join(f"• {q}" for q in questions))

    criteria = [str(item).strip() for item in intent.get("acceptance_criteria", []) if str(item).strip()]
    if criteria:
        blocks.append("结论 / 验证项：\n" + "\n".join(f"• {c}" for c in criteria))

    for section in intent.get("sections", []):
        if not isinstance(section, Mapping):
            continue
        sec_items = [
            str(entry.get("text") or "").strip()
            for entry in section.get("items", [])
            if isinstance(entry, Mapping) and str(entry.get("text") or "").strip()
        ]
        if sec_items:
            kind = str(section.get("kind") or "").strip()
            heading = {
                "context": "背景",
                "instructions": "说明",
                "constraints": "边界 / 注意事项",
                "expected_output": "产出",
                "notes": "补充",
                "results": "结果",
                "risks": "风险",
                "checks_tried": "已排查项",
            }.get(kind, kind)
            blocks.append(f"{heading}：\n" + "\n".join(f"• {text}" for text in sec_items))

    links = [
        item for item in intent.get("external_links", [])
        if isinstance(item, Mapping) and item.get("url")
    ]
    if links:
        link_lines = [
            f"• {str(link.get('title') or link.get('kind') or '链接').strip()}: {link['url']}"
            for link in links
        ]
        blocks.append("参考链接：\n" + "\n".join(link_lines))

    if (
        next_action
        and next_action not in {goal, problem, "阅读并确认"}
        and not goal.startswith(next_action)
    ):
        blocks.append(f"后续建议：{next_action}")

    return "\n\n".join(block for block in blocks if block).strip()


def build_inbound_collaboration_prompt(
    *,
    handoff_id: str,
    thread_id: str = "",
    sender_user_id: str,
    sender_display_name: str = "",
    recipient_user_id: str = "",
    workspace_label: str = "",
    collaboration_mode: str = "handoff",
    intent: Mapping[str, Any],
    downloaded_media_paths: list[str] | None = None,
    extracted_change_bundle: Mapping[str, Any] | None = None,
    replies: list[Mapping[str, Any]] | None = None,
    expect_reply: bool = False,
) -> str:
    """Build the mandatory, audit-attributed prompt injected into a recipient agent/CLI."""

    effective_thread = (thread_id or intent.get("thread_id") or handoff_id).strip()
    sender_label = (
        f"{sender_display_name} ({sender_user_id})"
        if sender_display_name and sender_display_name != sender_user_id
        else sender_user_id
    )
    recipient_label = recipient_user_id or "当前成员"
    mode = str(collaboration_mode or intent.get("collaboration_mode") or "handoff").strip()
    title = str(intent.get("title") or "").strip()
    problem = str(intent.get("problem") or "").strip()
    goal = str(intent.get("goal") or "").strip()
    next_action = str(intent.get("next_action") or "").strip()
    scope_summary = str(intent.get("scope_summary") or "").strip()
    intent_type = str(intent.get("intent_type") or "general_intent").strip()

    lines = [
        COLLABORATION_INBOUND_PREFIX,
        f"来源：{sender_label} -> 本机 ({recipient_label})",
        f"协作单号：{handoff_id} | 线程：{effective_thread} | 类型：{intent_type} | 模式：{mode}",
    ]
    if workspace_label:
        lines.append(f"目标工作区：{workspace_label}")
    lines.append(
        f"说明：本消息为同事 {sender_label} 通过 shared-context 同步给本机的协作要求，具体要求如下："
    )
    lines.append("")
    if title:
        lines.append(f"标题：{title}")
    if problem:
        lines.append(f"背景/问题：{problem}")
    if goal:
        lines.append(f"核心要求/目标：{goal}")
    if next_action and next_action != goal:
        lines.append(f"建议动作：{next_action}")
    if scope_summary:
        lines.append(f"相关范围：{scope_summary}")

    facts = [
        str(item.get("text") or "").strip()
        for item in intent.get("confirmed_facts", [])
        if isinstance(item, Mapping) and str(item.get("text") or "").strip()
    ]
    if facts:
        lines.append("已确认事实：")
        lines.extend(f"- {fact}" for fact in facts)

    questions = [str(item).strip() for item in intent.get("open_questions", []) if str(item).strip()]
    if questions:
        lines.append("待确认问题：")
        lines.extend(f"- {question}" for question in questions)

    criteria = [str(item).strip() for item in intent.get("acceptance_criteria", []) if str(item).strip()]
    if criteria:
        lines.append("验收/完成标准：")
        lines.extend(f"- {criterion}" for criterion in criteria)

    media_paths = [str(p).strip() for p in (downloaded_media_paths or []) if str(p).strip()]
    if media_paths:
        lines.append("已下载附件：")
        lines.extend(f"- {path}" for path in media_paths)

    bundle_summary = intent.get("change_bundle") if isinstance(intent.get("change_bundle"), Mapping) else None
    if isinstance(extracted_change_bundle, Mapping) and extracted_change_bundle.get("extracted_dir"):
        lines.append("已解包对方本地变更审阅包（请先读取 manifest.json / SUMMARY.md 了解完整改动）：")
        lines.append(f"- 审阅目录：{extracted_change_bundle['extracted_dir']}")
        if extracted_change_bundle.get("summary_path"):
            lines.append(f"- 变更总览：{extracted_change_bundle['summary_path']}")
        if extracted_change_bundle.get("manifest_path"):
            lines.append(f"- 总账清单：{extracted_change_bundle['manifest_path']}")
        for p in (extracted_change_bundle.get("patch_files") or [])[:12]:
            lines.append(f"- 代码/文本补丁：{p}")
        for d in (extracted_change_bundle.get("diff_files") or [])[:12]:
            lines.append(f"- Excel 配置差异：{d}")
        blobs = extracted_change_bundle.get("blob_files") or []
        if blobs:
            lines.append(
                f"- 附带二进制/原件（共 {len(blobs)} 个）："
                + ", ".join(str(b) for b in blobs[:6])
                + (f" 等" if len(blobs) > 6 else "")
            )
        lines.append(
            "  提示：如需查看某个修改文件的完整上下文，可结合 manifest.json 中的 repo_key / head_sha 直接读取本机对应仓库文件或 git show。"
        )
    elif bundle_summary:
        repos_desc = ", ".join(
            f"{r.get('repo_name') or r.get('repo_key')}({r.get('file_count', 0)}文件)"
            for r in (bundle_summary.get("repos") or [])[:6]
            if isinstance(r, Mapping)
        )
        lines.append(
            f"附带本地变更包：{bundle_summary.get('file_name', 'change-bundle.zip')} "
            f"（共 {bundle_summary.get('total_files', 0)} 个文件：补丁 {bundle_summary.get('patch_files', 0)}、"
            f"Excel 差异 {bundle_summary.get('excel_diff_files', 0)}、附带原件 {bundle_summary.get('blob_files', 0)}"
            + (f"；涉及仓库：{repos_desc}" if repos_desc else "")
            + "）"
        )
        lines.append(
            f"  获取方式：调用 `inbox_work_intents(action='read', handoff_id='{handoff_id}')` 即可自动下载并解包到本地审阅目录。"
        )

    links = [
        item for item in intent.get("external_links", []) if isinstance(item, Mapping) and item.get("url")
    ]
    if links:
        lines.append("参考链接：")
        for link in links:
            label = str(link.get("title") or link.get("kind") or "链接").strip()
            lines.append(f"- {label}: {link['url']}")

    valid_replies = [
        item
        for item in (replies or [])
        if isinstance(item, Mapping)
        and (str(item.get("summary") or "").strip() or str(item.get("details") or "").strip())
    ]
    if valid_replies:
        max_replies = 8
        total_replies = len(valid_replies)
        recent_replies = valid_replies[-max_replies:]
        lines.append("")
        header = (
            f"协作补充与回传记录（共 {total_replies} 条，以下展示最近 {len(recent_replies)} 条，请务必一并参考）："
            if total_replies > len(recent_replies)
            else f"协作补充与回传记录（共 {total_replies} 条，按时间顺序，请务必一并参考）："
        )
        lines.append(header)
        remaining_budget = 6000
        truncated_replies = False
        for idx, rep in enumerate(recent_replies, start=1):
            author_uid = str(rep.get("author_user_id") or "").strip()
            author_name = str(rep.get("author_display_name") or "").strip()
            author_label = (
                f"{author_name} ({author_uid})"
                if author_name and author_uid and author_name != author_uid
                else (author_name or author_uid or "同事")
            )
            created_raw = str(rep.get("created_at") or "").strip()
            time_tag = created_raw[:16].replace("T", " ") if created_raw else ""
            summary_txt = str(rep.get("summary") or "").strip()
            details_txt = str(rep.get("details") or "").strip()
            prefix = f"{idx}. [{time_tag}] {author_label}" if time_tag else f"{idx}. {author_label}"
            entry_lines: list[str] = []
            if summary_txt:
                entry_lines.append(f"{prefix}：{summary_txt}")
            else:
                entry_lines.append(f"{prefix}：")
            if details_txt and details_txt != summary_txt:
                entry_lines.append(details_txt)
            block = "\n".join(entry_lines)
            if len(block) > remaining_budget:
                if remaining_budget > 120:
                    lines.append(block[: remaining_budget - 1].rstrip() + "…")
                truncated_replies = True
                break
            lines.append(block)
            remaining_budget -= len(block)
        if truncated_replies or total_replies > len(recent_replies):
            lines.append(
                f"（如需查看全部完整回传记录，请调用 `inbox_work_intents(action='read', handoff_id='{handoff_id}')`。）"
            )

    lines.append("")
    if mode == "quick_query":
        lines.append(
            f"[回传约定] 本次为单次快查协作（单号 `{handoff_id}`，本机用户已在桌面弹窗授权启动）。"
            "请直接输出清晰、精炼的最终结论，无需再次反问确认；本终端结束后系统将按用户勾选自动采集你的最终回复回传给发起人。"
        )
    elif expect_reply or mode == "collaborate":
        lines.append(
            f"[回传约定] 本次协作关联单号 `{handoff_id}`。"
            "当你完成当前阶段的排查或操作、得出明确结论需要同步回发起人时，"
            "请先向本机用户简要汇报并征得确认，然后调用 shared-context MCP 工具 "
            f"`inbox_work_intents(action='reply', handoff_id='{handoff_id}', ...)` "
            "将精炼结论回传给发起人。"
        )
    else:
        lines.append(
            f"[协作参考] 本次协作单号 `{handoff_id}`。无需主动回传；如本机用户后续希望将结果同步回发起人，"
            f"可调用 `inbox_work_intents(action='reply', handoff_id='{handoff_id}', ...)`。"
        )
    return "\n".join(lines).strip()


def build_reply_continuation_prompt(
    *,
    handoff_id: str,
    thread_id: str = "",
    replier_user_id: str,
    replier_display_name: str = "",
    summary: str,
    details: str = "",
    status_hint: str = "replied",
    execution_agent: str = "",
    execution_mode: str = "",
    remote_session_id: str = "",
    origin_summary: str = "",
) -> str:
    """Build the mandatory, audit-attributed prompt injected back into the requester's session."""

    effective_thread = (thread_id or handoff_id).strip()
    replier_label = (
        f"{replier_display_name} ({replier_user_id})"
        if replier_display_name and replier_display_name != replier_user_id
        else replier_user_id
    )
    meta_parts = [f"协作单号：{handoff_id}", f"线程：{effective_thread}", f"状态：{status_hint}"]
    if execution_agent:
        meta_parts.append(f"执行端：{execution_agent}" + (f"/{execution_mode}" if execution_mode else ""))
    if remote_session_id:
        meta_parts.append(f"对端会话：{remote_session_id}")

    lines = [
        COLLABORATION_REPLY_PREFIX,
        f"来源：{replier_label} 已回传协作结果",
        " | ".join(meta_parts),
    ]
    if origin_summary:
        lines.append(f"原请求背景：{origin_summary}")
    lines.append(f"说明：以下为同事 {replier_label} 处理并回传的结论，请结合当前上下文继续处理：")
    lines.append("")
    if summary:
        lines.append(f"结论摘要：{summary}")
    if details and details.strip() != summary.strip():
        lines.append("详细内容：")
        lines.append(details.strip())
    return "\n".join(lines).strip()
