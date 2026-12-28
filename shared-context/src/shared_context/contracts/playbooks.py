"""Contracts, tolerant Markdown frontmatter codec, and safety rules for v4 MD-First storage.

Shared across ``central`` and ``plugin`` without coupling either side.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any, Mapping, Sequence

from .utils import now_iso, sha256_text


PLAYBOOK_SCHEMA_VERSION = 1
DESIGN_VAULT_SCHEMA_VERSION = 1
PLAYBOOK_ROUTE_SCOPE = "playbooks"

PLAYBOOK_KINDS = ("workflow", "guardrail", "lens")
PLAYBOOK_STATUSES = ("draft", "confirmed", "archived")
PLAYBOOK_VISIBILITIES = ("project", "team", "private")

# HTTP endpoints on Team Broker
PLAYBOOKS_UPSERT_PATH = "/playbooks/upsert"
PLAYBOOKS_LIST_PATH = "/playbooks/list"
PLAYBOOKS_SEARCH_PATH = "/playbooks/search"
PLAYBOOKS_READ_PATH = "/playbooks/read"
PLAYBOOKS_ACTION_PATH = "/playbooks/action"
PLAYBOOKS_DELETE_PATH = "/playbooks/delete"

DESIGNS_LIST_PATH = "/designs/list"
DESIGNS_SEARCH_PATH = "/designs/search"
DESIGNS_READ_PATH = "/designs/read"
DESIGNS_UPSERT_PATH = "/designs/upsert"
DESIGNS_ACTION_PATH = "/designs/action"

ADMIN_PLANES_STATUS_PATH = "/admin/planes/status"
ADMIN_PLANES_REINDEX_PATH = "/admin/planes/reindex"
ADMIN_PLANES_RESET_PATH = "/admin/planes/reset"

MAX_PLAYBOOK_TITLE_CHARS = 160
MAX_PLAYBOOK_SUMMARY_CHARS = 600
MAX_PLAYBOOK_BODY_CHARS = 32_000
MAX_PLAYBOOK_LIST_ITEMS = 24
MAX_PLAYBOOK_LIST_ITEM_CHARS = 200

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")
_WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s\"'<>|]{2,}")
_WIN_ABS_SLASH_RE = re.compile(r"(?<![A-Za-z0-9_:/])[A-Za-z]:/[^\s\"'<>|]{2,}")
_POSIX_USER_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home|root)/[^\s\"'<>|]{2,}")
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{20,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_UNSAFE_SEGMENT_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_YAML_SPECIAL_SCALAR = re.compile(r"[:#\[\]{},&*!|>%@`'\"]|^\s|\s$|^[-?]\s")


def validate_doc_id(doc_id: str, *, field_name: str = "id") -> str:
    cleaned = str(doc_id or "").strip()
    if not cleaned or _SAFE_ID_RE.fullmatch(cleaned) is None:
        raise ValueError(f"{field_name}_invalid")
    return cleaned


def safe_path_segment(value: str, *, fallback: str = "default", max_len: int = 64) -> str:
    cleaned = _UNSAFE_SEGMENT_RE.sub("_", str(value or "").strip()).strip(". _")
    if not cleaned or cleaned.upper() in _WINDOWS_RESERVED:
        cleaned = fallback
    return cleaned[:max_len]


def safe_doc_slug(text: str, *, fallback: str = "doc", max_len: int = 44) -> str:
    raw = str(text or "").strip()
    # Keep CJK + ASCII alnum, collapse separators to hyphens.
    slug = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "-", raw).strip("-")
    if not slug or slug.upper() in _WINDOWS_RESERVED:
        slug = fallback
    return slug[:max_len].rstrip("-") or fallback


def contains_local_absolute_path(text: str) -> bool:
    value = str(text or "")
    return bool(
        _WIN_ABS_PATH_RE.search(value)
        or _WIN_ABS_SLASH_RE.search(value)
        or _POSIX_USER_PATH_RE.search(value)
    )


def contains_secret_token(text: str) -> bool:
    value = str(text or "")
    return any(pattern.search(value) for pattern in _SECRET_PATTERNS)


def scrub_sensitive_text(text: str) -> str:
    """Scrub local machine paths and accidental secret tokens without breaking content."""

    value = str(text or "")
    value = _WIN_ABS_PATH_RE.sub("<local-path>", value)
    value = _WIN_ABS_SLASH_RE.sub("<local-path>", value)
    value = _POSIX_USER_PATH_RE.sub("<local-path>", value)
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("<redacted-secret>", value)
    return value


def _clean_str_list(
    values: Any,
    *,
    max_items: int = MAX_PLAYBOOK_LIST_ITEMS,
    max_item_chars: int = MAX_PLAYBOOK_LIST_ITEM_CHARS,
) -> list[str]:
    if isinstance(values, str):
        raw_items: Sequence[Any] = [values]
    elif isinstance(values, (list, tuple)):
        raw_items = values
    else:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        text = scrub_sensitive_text(" ".join(str(item or "").split())).strip()
        if not text:
            continue
        text = text[:max_item_chars]
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
        if len(result) >= max_items:
            break
    return result


def normalize_playbook_payload(
    payload: Mapping[str, Any],
    *,
    owner_user_id: str = "",
    owner_name: str = "",
    owner_role: str = "",
) -> dict[str, Any]:
    """Tolerantly normalize a playbook upsert/edit payload while preserving unknown extra keys."""

    raw = dict(payload)
    kind = str(raw.get("kind") or "workflow").strip().casefold()
    if kind not in PLAYBOOK_KINDS:
        kind = "workflow"

    status = str(raw.get("status") or "draft").strip().casefold()
    if status not in PLAYBOOK_STATUSES:
        status = "draft"

    visibility = str(raw.get("visibility") or "project").strip().casefold()
    if visibility not in PLAYBOOK_VISIBILITIES:
        visibility = "project"

    title = scrub_sensitive_text(" ".join(str(raw.get("title") or "").split()))[
        :MAX_PLAYBOOK_TITLE_CHARS
    ]
    summary = scrub_sensitive_text(" ".join(str(raw.get("summary") or "").split()))[
        :MAX_PLAYBOOK_SUMMARY_CHARS
    ]
    body = scrub_sensitive_text(str(raw.get("body") or raw.get("content") or "")).strip()
    if len(body) > MAX_PLAYBOOK_BODY_CHARS:
        body = body[:MAX_PLAYBOOK_BODY_CHARS].rstrip()

    if not title:
        raise ValueError("playbook_title_required")
    if not body:
        raise ValueError("playbook_body_required")
    if not summary:
        first_line = next(
            (
                line.lstrip("#- ").strip()
                for line in body.splitlines()
                if line.strip() and not line.strip().startswith("#")
            ),
            title,
        )
        summary = first_line[:MAX_PLAYBOOK_SUMMARY_CHARS]

    project_id = str(raw.get("project_id") or "").strip()
    effective_owner = str(owner_user_id or raw.get("owner_user_id") or "").strip()
    if not effective_owner:
        raise ValueError("playbook_owner_required")

    playbook_id = str(raw.get("id") or raw.get("playbook_id") or "").strip()
    if playbook_id:
        validate_doc_id(playbook_id, field_name="playbook_id")

    triggers = _clean_str_list(raw.get("triggers"))
    tools_used = _clean_str_list(raw.get("tools_used"))
    skills_used = _clean_str_list(raw.get("skills_used"))
    touched_patterns = _clean_str_list(raw.get("touched_patterns"))
    tags = _clean_str_list(raw.get("tags"))

    source_session_count = max(1, int(raw.get("source_session_count", 1) or 1))
    revision = max(0, int(raw.get("revision", 0) or 0))

    frontmatter: dict[str, Any] = {
        "schema_version": int(raw.get("schema_version") or PLAYBOOK_SCHEMA_VERSION),
        "id": playbook_id,
        "project_id": project_id,
        "owner_user_id": effective_owner,
        "owner_name": str(owner_name or raw.get("owner_name") or "").strip()[:80],
        "owner_role": str(owner_role or raw.get("owner_role") or "").strip()[:80],
        "kind": kind,
        "status": status,
        "visibility": visibility,
        "title": title,
        "summary": summary,
        "triggers": triggers,
        "tools_used": tools_used,
        "skills_used": skills_used,
        "touched_patterns": touched_patterns,
        "tags": tags,
        "source_session_count": source_session_count,
        "revision": revision,
        "created_at": str(raw.get("created_at") or "").strip(),
        "updated_at": str(raw.get("updated_at") or "").strip(),
    }

    # Tolerantly preserve any extra frontmatter keys for forward compatibility.
    reserved = set(frontmatter) | {"body", "content", "playbook_id", "expected_revision"}
    for key, value in raw.items():
        if key not in reserved and isinstance(key, str) and key.strip():
            frontmatter[key] = value

    return {
        "id": playbook_id,
        "frontmatter": frontmatter,
        "body": body,
    }


def make_playbook_id(owner_user_id: str, project_id: str, title: str) -> str:
    seed = f"playbook.v1:{owner_user_id}:{project_id}:{title}:{now_iso()}"
    return f"pb_{sha256_text(seed)[-12:]}"


# ---------------------------------------------------------------------------
# Tolerant YAML/JSON Frontmatter Codec (zero external dependencies)
# ---------------------------------------------------------------------------


def _format_yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = str(value)
    if not text:
        return '""'
    if (
        "\n" in text
        or "\r" in text
        or text.casefold() in {"true", "false", "null", "yes", "no", "~"}
        or _YAML_SPECIAL_SCALAR.search(text)
    ):
        return json.dumps(text, ensure_ascii=False)
    # Quote numeric-looking strings so they stay strings on round-trip.
    try:
        float(text)
        return json.dumps(text, ensure_ascii=False)
    except ValueError:
        return text


def _parse_yaml_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text or text in {"null", "~"}:
        return ""
    if text == "true":
        return True
    if text == "false":
        return False
    if text.startswith(("{", "[", '"')):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    if text.startswith("'") and text.endswith("'") and len(text) >= 2:
        return text[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    if re.fullmatch(r"-?\d+\.\d+", text):
        try:
            return float(text)
        except ValueError:
            return text
    return text


def render_markdown_document(frontmatter: Mapping[str, Any], body: str) -> str:
    """Render a human-readable Markdown document with YAML frontmatter."""

    lines: list[str] = ["---"]
    for key, value in frontmatter.items():
        clean_key = str(key).strip()
        if not clean_key:
            continue
        if isinstance(value, list):
            if not value:
                lines.append(f"{clean_key}: []")
            elif all(isinstance(item, (str, int, float, bool)) for item in value):
                lines.append(f"{clean_key}:")
                for item in value:
                    lines.append(f"  - {_format_yaml_scalar(item)}")
            else:
                lines.append(f"{clean_key}: {_format_yaml_scalar(value)}")
        elif isinstance(value, dict):
            lines.append(f"{clean_key}: {_format_yaml_scalar(value)}")
        else:
            lines.append(f"{clean_key}: {_format_yaml_scalar(value)}")
    lines.append("---")
    body_text = str(body or "").replace("\r\n", "\n").strip()
    if body_text:
        return "\n".join(lines) + "\n\n" + body_text + "\n"
    return "\n".join(lines) + "\n"


def parse_markdown_document(raw_text: str) -> tuple[dict[str, Any], str]:
    """Tolerantly parse YAML frontmatter + Markdown body; never crashes on hand edits."""

    text = str(raw_text or "").lstrip("\ufeff").replace("\r\n", "\n")
    if not text.startswith("---\n") and text.strip() != "---":
        return {}, text.strip()
    lines = text.split("\n")
    end_index = -1
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_index = idx
            break
    if end_index < 0:
        return {}, text.strip()

    fm_lines = lines[1:end_index]
    body = "\n".join(lines[end_index + 1 :]).strip()
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    idx = 0
    while idx < len(fm_lines):
        line = fm_lines[idx]
        stripped = line.strip()
        idx += 1
        if not stripped or stripped.startswith("#"):
            continue
        if current_list_key is not None and re.match(r"^\s+-\s*", line):
            item_raw = re.sub(r"^\s+-\s*", "", line, count=1)
            meta[current_list_key].append(_parse_yaml_scalar(item_raw))
            continue
        current_list_key = None
        if ":" not in line:
            continue
        key_raw, val_raw = line.split(":", 1)
        key = key_raw.strip()
        if not key:
            continue
        val_stripped = val_raw.strip()
        if val_stripped == "":
            # Might be a multiline list following on indented `- ` lines.
            if idx < len(fm_lines) and re.match(r"^\s+-\s*", fm_lines[idx]):
                meta[key] = []
                current_list_key = key
            else:
                meta[key] = ""
            continue
        if val_stripped in {"|", ">", "|-", ">-"}:
            block: list[str] = []
            while idx < len(fm_lines) and (
                fm_lines[idx].startswith("  ") or fm_lines[idx].strip() == ""
            ):
                block.append(fm_lines[idx][2:] if fm_lines[idx].startswith("  ") else "")
                idx += 1
            meta[key] = "\n".join(block).strip()
            continue
        meta[key] = _parse_yaml_scalar(val_stripped)
    return meta, body


@dataclass
class SessionWorkflowTrace:
    """Privacy-safe execution trace extracted from one local Agent session."""

    session_key: str
    workspace_id: str
    project_id: str
    agent_name: str
    occurred_at: str
    user_goal: str
    skills_and_rules_read: list[str] = field(default_factory=list)
    tools_invoked: list[str] = field(default_factory=list)
    touched_patterns: list[str] = field(default_factory=list)
    human_corrections: list[str] = field(default_factory=list)
    user_directives: list[str] = field(default_factory=list)
    verification_signals: list[str] = field(default_factory=list)
    key_exchanges: list[str] = field(default_factory=list)
    turn_count: int = 0
    source_path_hash: str = ""

    def as_prompt_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent_name,
            "occurred_at": self.occurred_at,
            "turn_count": self.turn_count,
            "user_goal": scrub_sensitive_text(self.user_goal)[:1200],
            "skills_and_rules_read": _clean_str_list(self.skills_and_rules_read, max_items=24),
            "tools_invoked": _clean_str_list(self.tools_invoked, max_items=32),
            "touched_patterns": _clean_str_list(self.touched_patterns, max_items=24),
            "human_corrections": _clean_str_list(
                self.human_corrections, max_items=12, max_item_chars=400
            ),
            "user_directives": _clean_str_list(
                self.user_directives, max_items=12, max_item_chars=320
            ),
            "verification_signals": _clean_str_list(
                self.verification_signals, max_items=12, max_item_chars=300
            ),
            "key_exchanges": _clean_str_list(
                self.key_exchanges, max_items=12, max_item_chars=450
            ),
        }


__all__ = [
    "ADMIN_PLANES_REINDEX_PATH",
    "ADMIN_PLANES_RESET_PATH",
    "ADMIN_PLANES_STATUS_PATH",
    "DESIGNS_ACTION_PATH",
    "DESIGNS_LIST_PATH",
    "DESIGNS_READ_PATH",
    "DESIGNS_SEARCH_PATH",
    "DESIGNS_UPSERT_PATH",
    "DESIGN_VAULT_SCHEMA_VERSION",
    "MAX_PLAYBOOK_BODY_CHARS",
    "MAX_PLAYBOOK_LIST_ITEMS",
    "MAX_PLAYBOOK_LIST_ITEM_CHARS",
    "MAX_PLAYBOOK_SUMMARY_CHARS",
    "MAX_PLAYBOOK_TITLE_CHARS",
    "PLAYBOOKS_ACTION_PATH",
    "PLAYBOOKS_DELETE_PATH",
    "PLAYBOOKS_LIST_PATH",
    "PLAYBOOKS_READ_PATH",
    "PLAYBOOKS_SEARCH_PATH",
    "PLAYBOOKS_UPSERT_PATH",
    "PLAYBOOK_KINDS",
    "PLAYBOOK_ROUTE_SCOPE",
    "PLAYBOOK_SCHEMA_VERSION",
    "PLAYBOOK_STATUSES",
    "PLAYBOOK_VISIBILITIES",
    "SessionWorkflowTrace",
    "contains_local_absolute_path",
    "contains_secret_token",
    "make_playbook_id",
    "normalize_playbook_payload",
    "parse_markdown_document",
    "render_markdown_document",
    "safe_doc_slug",
    "safe_path_segment",
    "scrub_sensitive_text",
    "validate_doc_id",
]
