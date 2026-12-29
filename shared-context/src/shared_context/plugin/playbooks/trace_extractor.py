"""Privacy-safe Session Workflow Trace extractor for all 5 supported Agents.

Captures concrete, reusable workflow anchors from local Agent session logs
WITHOUT uploading source code bodies, local absolute paths, or secrets:
- ``skills_and_rules_read``: repo-relative Skill / Rule / Workflow docs actually read
- ``tools_invoked``: MCP tools (e.g. ``unityMCP:*``, ``qz_gateway:*``), Unity menu
  items, and project scripts/commands invoked
- ``touched_patterns``: directory + suffix patterns modified (e.g. ``qz_config/Skill/*.xlsx``)
- ``human_corrections``: user corrective / guardrail utterances
- ``verification_signals``: tests, exports, and user confirmation cues
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

from ...agent_identity import canonical_agent_name
from ...contracts.models import WorkspaceRecord
from ...contracts.playbooks import SessionWorkflowTrace, scrub_sensitive_text
from ...contracts.utils import now_iso, sha256_text
from ..conversation_sources import AgentHistoryResolverRegistry


INTERNAL_LLM_MARKER = "[shared-context-internal-llm]"

_SKILL_OR_RULE_PATH_RE = re.compile(
    r"(?i)(?:^|/)("
    r"AGENTS\.md|CLAUDE\.md|SKILL\.md|"
    r"\.(?:agents|cursor|codex|codemaker)/[^\s\"'`,;)]+|"
    r"(?:rules|skills|workflows)/[^\s\"'`,;)]+\.(?:mdc|md|txt|yaml|yml|json)"
    r")$"
)
_INLINE_SKILL_OR_RULE_RE = re.compile(
    r"(?i)(?:[A-Za-z]:[/\\][^\s\"'`,;)]*[/\\])?"
    r"("
    r"\.(?:agents|cursor|codex|codemaker)[/\\](?:rules|skills|workflows)[/\\][^\s\"'`,;)]+\.(?:mdc|md|txt|yaml|yml|json)|"
    r"(?:[A-Za-z0-9_.-]+[/\\]){0,4}(?:SKILL\.md|AGENTS\.md|CLAUDE\.md)"
    r")"
)
_SYSTEM_USER_PREFIXES = (
    "<SYSTEM_MESSAGE>",
    "[shared-context",
    "# AGENTS.md instructions for",
    "<environment_context>",
    "<turn_aborted>",
    "<INSTRUCTIONS>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<CONTEXT_SUMMARY>",
)
_NOISE_TOOL_NAMES = frozenset(
    {
        "updatefocus",
        "updatesteps",
        "managetask",
        "schedule",
        "askquestion",
        "listpluginaccounts",
        "listresources",
        "listmcpresources",
        "listmcpresourcetemplates",
        "sendmessage",
        "managesubagents",
        "definesubagent",
    }
)
_READ_ONLY_SHELL_RE = re.compile(
    r"(?i)^\s*(?:"
    r"ls|dir|pwd|cd|echo|cat|type|head|tail|wc|rg|grep|find|where|which|"
    r"test-path|get-content|get-item|get-childitem|get-location|get-command|select-string|"
    r"write-output|write-host|split-path|join-path|\[console\]::|"
    r"if\s*\(|foreach\s*\(|while\s*\(|#|expression=|"
    r"git\s+(?:-C\s+\S+\s+)?(?:status|log|diff|branch|rev-parse|show|hash-object|ls-files|grep)"
    r")\b"
)
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/=]{120,}")
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_STRIP_XML_BLOCKS_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE|environment_context|turn_aborted)>.*?"
    r"</(?:ADDITIONAL_METADATA|CONTEXT_SUMMARY|SYSTEM_MESSAGE|environment_context|turn_aborted)>",
    re.DOTALL,
)
_READ_TOOL_NAMES = frozenset(
    {
        "read",
        "readfile",
        "viewfile",
        "openfile",
        "getfile",
        "read_file",
        "view_file",
    }
)
_WRITE_TOOL_NAMES = frozenset(
    {
        "write",
        "edit",
        "multiedit",
        "applypatch",
        "createfile",
        "writefile",
        "editfile",
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
_SHELL_TOOL_NAMES = frozenset(
    {
        "bash",
        "shell",
        "exec",
        "execcommand",
        "runcommand",
        "run_command",
        "terminal",
        "powershell",
        "command",
    }
)
_SELF_MCP_PREFIXES = (
    "shared-context",
    "shared_context",
    "consult_context",
    "read_context",
    "handoff_work_intent",
    "inbox_work_intents",
    "manage_my_methods",
    "manage_context_access",
    "shared_context_setup",
    "get_module_brief",
    "review_conflicts",
)
_PATCH_FILE_RE = re.compile(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s+(.+?)\s*$", re.MULTILINE)
_CORRECTION_RE = re.compile(
    r"(?:不对|不要|不能|别直接|不应该|不要改|不要手改|必须先|一定要先|先用|改用|应该先|注意不要|不能直接|坑|"
    r"don't|do not|never|must first|instead of|wrong)",
    re.IGNORECASE,
)
_VERIFICATION_USER_RE = re.compile(
    r"(?:好了|可以了|生效了|跑通了|通过了|没问题|对了|正常了|验收通过|ok了|works|passed|looks good)",
    re.IGNORECASE,
)
_VERIFICATION_CMD_RE = re.compile(
    r"\b(?:pytest|unittest|npm\s+test|pnpm\s+test|cargo\s+test|dotnet\s+test|tsc|vite\s+build|"
    r"export|validate|check|verify|build|lint)\b",
    re.IGNORECASE,
)
_SCRIPT_CMD_RE = re.compile(
    r"(?:python(?:3)?|node|pnpm|npm|powershell|pwsh|bash|sh|dotnet|unity|cargo)\s+([^\n|;&]{2,90})",
    re.IGNORECASE,
)


def _walk_dicts(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from _walk_dicts(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk_dicts(v)


def _compact_name(raw: Any) -> str:
    return "".join(ch for ch in str(raw or "").casefold() if ch.isalnum())


def _normalize_repo_rel(raw_path: str, workspace_root: Path | None) -> str:
    cleaned = str(raw_path or "").strip().strip('"').strip("'").replace("\\", "/")
    if not cleaned:
        return ""
    if workspace_root is not None:
        root = workspace_root.resolve()
        candidate = Path(cleaned).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            rel = candidate.resolve(strict=False).relative_to(root).as_posix()
            return rel.strip("/")
        except (OSError, ValueError):
            pass
    # Fall back to tail relative path if it looks like a skill/rule path without leaking root
    match = _SKILL_OR_RULE_PATH_RE.search(cleaned)
    if match:
        return match.group(1).lstrip("/")
    if not re.match(r"^[A-Za-z]:/|^/", cleaned):
        return cleaned.strip("/")
    return ""


def _to_touched_pattern(rel_path: str) -> str:
    norm = str(rel_path or "").replace("\\", "/").strip("/")
    if not norm:
        return ""
    lowered = norm.casefold()
    if lowered.startswith((".tmp/", ".codex/visualizations/", "tmp/")):
        return ""
    p = Path(norm)
    suffix = p.suffix.lower()
    parts = p.parts
    if len(parts) <= 1:
        return norm
    # Keep up to 2 meaningful parent dirs + *.ext so pattern is concrete yet reusable
    dir_parts = parts[:-1]
    prefix = "/".join(dir_parts[:3])
    if suffix:
        return f"{prefix}/*{suffix}"
    return f"{prefix}/*"


def _is_skill_or_rule_path(rel_path: str) -> bool:
    return bool(_SKILL_OR_RULE_PATH_RE.search(str(rel_path or "").replace("\\", "/")))


def _extract_inline_skill_paths(text: str, workspace_root: Path | None) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _INLINE_SKILL_OR_RULE_RE.finditer(str(text or "")):
        raw = match.group(1).replace("\\", "/")
        if raw.startswith("./"):
            raw = raw[2:]
        if "*" in raw or "?" in raw:
            continue
        norm = _normalize_repo_rel(raw, workspace_root) or raw
        key = norm.casefold()
        if norm and key not in seen:
            seen.add(key)
            found.append(norm)
    return found


def _summarize_shell_command(cmd: str, workspace_root: Path | None) -> tuple[str, list[str], bool]:
    """Return (sanitized_tool_entry, skills_read_from_cmd, is_verification_cmd)."""

    raw = " ".join(str(cmd or "").split()).strip()
    if not raw:
        return "", [], False
    skills_from_cmd = _extract_inline_skill_paths(raw, workspace_root)
    # Strip workspace absolute path prefix into relative form
    if workspace_root is not None:
        ws_posix = workspace_root.resolve().as_posix()
        ws_win = str(workspace_root.resolve())
        raw = raw.replace(ws_win + "\\", "").replace(ws_win, ".")
        raw = raw.replace(ws_posix + "/", "").replace(ws_posix, ".")
    # Drop huge base64 payload dumps or pure inspection one-liners
    if _BASE64_BLOB_RE.search(raw):
        return "", skills_from_cmd, False
    # Split compound shell commands and keep first meaningful non-inspection segment
    segments = [seg.strip() for seg in re.split(r"\s*(?:;|&&|\|\|)\s*", raw) if seg.strip()]
    meaningful = [
        seg for seg in segments
        if not _READ_ONLY_SHELL_RE.match(seg)
        and not seg.startswith("$")
    ]
    if not meaningful:
        # Check if an assignment wraps a real CLI/script call (e.g. $env:X='1'; pytest ...)
        return "", skills_from_cmd, False
    primary = meaningful[0]
    is_verify = bool(_VERIFICATION_CMD_RE.search(raw))
    m = _SCRIPT_CMD_RE.search(primary)
    if m:
        snippet = scrub_sensitive_text(m.group(0))[:110]
        return f"cmd:{snippet}", skills_from_cmd, is_verify
    # Also recognize direct project CLIs (popo-cli, uv, pytest, lua, etc.)
    first_tok = primary.split(" ", 1)[0].casefold().strip("&'\"")
    if first_tok in {"popo-cli", "pytest", "uv", "git", "lua", "luac", "cmake", "msbuild", "kubectl", "docker"}:
        return f"cmd:{scrub_sensitive_text(primary)[:110]}", skills_from_cmd, is_verify
    if _READ_ONLY_SHELL_RE.match(primary):
        return "", skills_from_cmd, False
    return f"cmd:{scrub_sensitive_text(primary)[:100]}", skills_from_cmd, is_verify


def _unwrap_tool_input(raw_input: Any) -> dict[str, Any]:
    if isinstance(raw_input, dict):
        out: dict[str, Any] = {}
        for k, v in raw_input.items():
            if isinstance(v, str) and len(v) >= 2 and v[0] in {'"', '{', '['}:
                try:
                    out[k] = json.loads(v)
                    continue
                except json.JSONDecodeError:
                    pass
            out[k] = v
        return out
    if isinstance(raw_input, str):
        try:
            obj = json.loads(raw_input)
            if isinstance(obj, dict):
                return _unwrap_tool_input(obj)
        except json.JSONDecodeError:
            pass
    return {}


def _extract_mcp_or_tool_label(
    raw_tool_name: str,
    tool_input: Any,
    workspace_root: Path | None,
) -> tuple[str, list[str], list[str], bool]:
    """Return (tool_label, skill_reads, touched_paths, is_verification)."""

    name = str(raw_tool_name or "").strip()
    if not name:
        return "", [], [], False
    lowered = name.casefold()
    if any(prefix in lowered for prefix in _SELF_MCP_PREFIXES):
        return "", [], [], False

    compact = _compact_name(name)
    if compact in _NOISE_TOOL_NAMES:
        return "", [], [], False
    parsed_input = _unwrap_tool_input(tool_input)

    skills_read: list[str] = []
    touched_paths: list[str] = []

    # 1. File read tools -> capture Skill/Rule/Workflow files read!
    if compact in _READ_TOOL_NAMES:
        for k in ("path", "Path", "file_path", "filePath", "target_file"):
            v = parsed_input.get(k)
            if isinstance(v, str):
                rel = _normalize_repo_rel(v, workspace_root)
                if rel and _is_skill_or_rule_path(rel):
                    skills_read.append(rel)
                else:
                    skills_read.extend(_extract_inline_skill_paths(v, workspace_root))
        return "", skills_read, [], False

    # 2. File write/patch tools -> capture touched directory/suffix patterns
    if compact in _WRITE_TOOL_NAMES:
        if compact == "applypatch":
            patch_text = (
                tool_input
                if isinstance(tool_input, str)
                else str(parsed_input.get("patch") or parsed_input.get("input") or "")
            )
            for path_str in _PATCH_FILE_RE.findall(patch_text):
                rel = _normalize_repo_rel(path_str, workspace_root)
                if rel:
                    touched_paths.append(rel)
        else:
            for k in ("path", "Path", "file_path", "filePath", "TargetFile", "destination"):
                v = parsed_input.get(k)
                if isinstance(v, str):
                    rel = _normalize_repo_rel(v, workspace_root)
                    if rel:
                        touched_paths.append(rel)
        return "", [], touched_paths, False

    # 3. Shell / command execution tools -> capture meaningful project script/verify commands & inline Skill reads
    if compact in _SHELL_TOOL_NAMES:
        cmd = str(
            parsed_input.get("command")
            or parsed_input.get("CommandLine")
            or parsed_input.get("cmd")
            or (tool_input if isinstance(tool_input, str) else "")
        )
        label, cmd_skills, is_verify = _summarize_shell_command(cmd, workspace_root)
        return label, cmd_skills, [], is_verify

    # 4. MCP / Unity / Gateway / Domain tools -> HIGH VALUE WORKFLOW ANCHOR!
    # Enrich generic MCP dispatchers (call_mcp_tool, execute_menu_item, invoke_tool) with concrete target!
    if compact == "callmcptool":
        server = str(parsed_input.get("ServerName") or parsed_input.get("server_name") or "").strip()
        subtool = str(parsed_input.get("ToolName") or parsed_input.get("tool_name") or "").strip()
        if any(prefix in server.casefold() or prefix in subtool.casefold() for prefix in _SELF_MCP_PREFIXES):
            return "", [], [], False
        sub_args = parsed_input.get("Arguments") or parsed_input.get("arguments") or {}
        if isinstance(sub_args, dict):
            menu = str(sub_args.get("menu_path") or sub_args.get("menuItem") or sub_args.get("tool_name") or "").strip()
            action = str(sub_args.get("action") or "").strip()
            if menu:
                return f"{server}:{subtool}({scrub_sensitive_text(menu)[:64]})", [], [], False
            if action:
                return f"{server}:{subtool}.{action}", [], [], False
        if server and subtool:
            return f"{server}:{subtool}", [], [], False
        return subtool or server, [], [], False

    if "executemenuitem" in compact:
        menu = str(
            parsed_input.get("menu_path")
            or parsed_input.get("menuPath")
            or parsed_input.get("menu_item")
            or ""
        ).strip()
        if menu:
            return f"unityMenu:{scrub_sensitive_text(menu)[:80]}", [], [], False

    # Generic named tool (e.g. mcp__unityMCP__manage_scene, mcp__qz_gateway__invoke_tool)
    clean_label = name
    if clean_label.startswith("mcp__"):
        clean_label = clean_label[5:].replace("__", ":", 1)
    action = str(parsed_input.get("action") or parsed_input.get("tool_name") or "").strip()
    if action and len(action) <= 40:
        clean_label = f"{clean_label}({action})"
    is_verify = "test" in lowered or "verify" in lowered or "validate" in lowered
    return scrub_sensitive_text(clean_label)[:100], [], [], is_verify


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = str(block.get("type") or "").casefold()
                if btype in {"text", "input_text", "output_text", ""}:
                    txt = block.get("text") or block.get("content")
                    if isinstance(txt, str) and txt.strip():
                        parts.append(txt)
        return "\n".join(parts)
    if isinstance(content, dict):
        txt = content.get("text") or content.get("content")
        if isinstance(txt, str):
            return txt
    return ""


def _add_unique(target: list[str], value: str, *, limit: int = 32) -> None:
    cleaned = " ".join(str(value or "").split()).strip()
    if not cleaned or len(target) >= limit:
        return
    if cleaned.casefold() not in {x.casefold() for x in target}:
        target.append(cleaned)


def extract_trace_from_jsonl(
    path: Path,
    *,
    agent_name: str,
    workspace_id: str,
    project_id: str,
    workspace_root: Path | None = None,
    max_lines: int = 4000,
) -> SessionWorkflowTrace | None:
    """Parse one JSONL transcript (Codex / Claude / Cursor) into a privacy-safe Workflow Trace."""

    user_turns: list[str] = []
    skills_read: list[str] = []
    tools_invoked: list[str] = []
    touched_patterns: list[str] = []
    human_corrections: list[str] = []
    user_directives: list[str] = []
    verification_signals: list[str] = []
    key_exchanges: list[str] = []
    latest_ts = ""
    turn_count = 0

    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                if line_no > max_lines:
                    break
                if INTERNAL_LLM_MARKER in raw_line:
                    return None
                try:
                    record = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                ts = str(record.get("timestamp") or record.get("created_at") or "").strip()
                if ts:
                    latest_ts = ts

                # 1. Extract user/assistant messages across Codex / Claude / Cursor / Antigravity schemas
                role = ""
                text = ""
                rec_type = str(record.get("type") or "").strip()
                payload = record.get("payload") if isinstance(record.get("payload"), dict) else None
                message = record.get("message") if isinstance(record.get("message"), dict) else None

                if rec_type == "USER_INPUT":
                    role = "user"
                    raw_u = _extract_text_from_content(record.get("content"))
                    m_req = _USER_REQUEST_RE.search(raw_u)
                    text = m_req.group(1) if m_req else _STRIP_XML_BLOCKS_RE.sub("", raw_u)
                elif rec_type == "PLANNER_RESPONSE":
                    role = "assistant"
                    text = _extract_text_from_content(record.get("content"))
                elif rec_type == "SYSTEM_MESSAGE":
                    continue
                elif payload and payload.get("type") == "message":
                    role = str(payload.get("role") or "").casefold()
                    text = _extract_text_from_content(payload.get("content"))
                elif payload and payload.get("type") in {"user_message", "agent_message"}:
                    role = "user" if payload.get("type") == "user_message" else "assistant"
                    text = str(payload.get("message") or payload.get("text") or "")
                elif message:
                    role = str(message.get("role") or record.get("type") or "").casefold()
                    text = _extract_text_from_content(message.get("content"))
                elif record.get("role"):
                    role = str(record.get("role") or "").casefold()
                    text = _extract_text_from_content(record.get("content") or record.get("text"))

                if INTERNAL_LLM_MARKER in text:
                    return None

                raw_trimmed = text.strip()
                if role == "user" and any(raw_trimmed.startswith(p) for p in _SYSTEM_USER_PREFIXES):
                    # Still mine any Skill paths injected into Codex skill/system blocks? No, ignore bootstrap boilerplate.
                    raw_trimmed = ""

                cleaned_text = scrub_sensitive_text(" ".join(raw_trimmed.split())).strip()
                if role == "user" and cleaned_text:
                    turn_count += 1
                    user_turns.append(cleaned_text[:600])
                    if len(cleaned_text) >= 8:
                        _add_unique(user_directives, cleaned_text[:300], limit=12)
                    if len(cleaned_text) >= 12 and _CORRECTION_RE.search(cleaned_text):
                        _add_unique(human_corrections, cleaned_text[:360], limit=12)
                    if _VERIFICATION_USER_RE.search(cleaned_text):
                        _add_unique(verification_signals, f"user_confirm:{cleaned_text[:180]}", limit=12)
                    if len(key_exchanges) < 12:
                        key_exchanges.append(f"USER: {cleaned_text[:360]}")
                elif role == "assistant" and cleaned_text:
                    if len(key_exchanges) < 12 and len(cleaned_text) >= 24:
                        key_exchanges.append(f"AI: {cleaned_text[:320]}")

                # 2. Extract tool calls & file references anywhere inside the record
                for node in _walk_dicts(record):
                    ntype = str(node.get("type") or "").casefold()
                    tname = str(
                        node.get("name") or node.get("tool_name") or node.get("toolName") or ""
                    ).strip()
                    if not tname:
                        continue
                    if ntype not in {
                        "tool_use",
                        "tooluse",
                        "function_call",
                        "custom_tool_call",
                        "tool_call",
                        "",
                    }:
                        continue
                    if ntype == "" and not any(
                        k in node for k in ("input", "arguments", "tool_input", "args")
                    ):
                        continue
                    tinput = (
                        node.get("input")
                        or node.get("arguments")
                        or node.get("tool_input")
                        or node.get("args")
                    )
                    label, s_reads, t_paths, is_verify = _extract_mcp_or_tool_label(
                        tname, tinput, workspace_root
                    )
                    if label:
                        _add_unique(tools_invoked, label, limit=32)
                        if is_verify:
                            _add_unique(verification_signals, label, limit=12)
                    for sr in s_reads:
                        _add_unique(skills_read, sr, limit=24)
                    for tp in t_paths:
                        pat = _to_touched_pattern(tp)
                        if pat:
                            _add_unique(touched_patterns, pat, limit=24)
    except OSError:
        return None

    if not user_turns and not tools_invoked:
        return None

    goal_parts = user_turns[:2]
    if len(user_turns) > 2:
        goal_parts.append(user_turns[-1])
    user_goal = " | ".join(goal_parts)[:1200]

    return SessionWorkflowTrace(
        session_key=sha256_text(f"{agent_name}:{path.name}:{user_goal[:120]}")[-16:],
        workspace_id=workspace_id,
        project_id=project_id,
        agent_name=canonical_agent_name(agent_name),
        occurred_at=latest_ts or now_iso(),
        user_goal=user_goal,
        skills_and_rules_read=skills_read,
        tools_invoked=tools_invoked,
        touched_patterns=touched_patterns,
        human_corrections=human_corrections,
        user_directives=user_directives,
        verification_signals=verification_signals,
        key_exchanges=key_exchanges,
        turn_count=turn_count,
        source_path_hash=sha256_text(str(path))[-16:],
    )


def extract_trace_from_inbox_events(
    events: list[Mapping[str, Any]],
    *,
    session_key: str,
    agent_name: str,
    workspace_id: str,
    project_id: str,
    workspace_root: Path | None = None,
) -> SessionWorkflowTrace | None:
    """Build a Workflow Trace from Hook Inbox events (Antigravity / CodeMaker CLI)."""

    user_turns: list[str] = []
    skills_read: list[str] = []
    tools_invoked: list[str] = []
    touched_patterns: list[str] = []
    human_corrections: list[str] = []
    user_directives: list[str] = []
    verification_signals: list[str] = []
    key_exchanges: list[str] = []
    latest_ts = ""

    for ev in events:
        ts = str(ev.get("timestamp") or ev.get("created_at") or "").strip()
        if ts:
            latest_ts = ts
        role = str(ev.get("role") or "").casefold()
        text = scrub_sensitive_text(" ".join(str(ev.get("text") or ev.get("content") or "").split()))
        if INTERNAL_LLM_MARKER in text:
            return None
        if role == "user" and text:
            user_turns.append(text[:600])
            if len(text) >= 12 and _CORRECTION_RE.search(text):
                _add_unique(human_corrections, text[:360], limit=12)
            if _VERIFICATION_USER_RE.search(text):
                _add_unique(verification_signals, f"user_confirm:{text[:180]}", limit=12)
            if len(key_exchanges) < 10:
                key_exchanges.append(f"USER: {text[:360]}")
        elif role == "assistant" and text:
            if len(key_exchanges) < 10 and len(text) >= 24:
                key_exchanges.append(f"AI: {text[:320]}")
        for tool in ev.get("tools_used") or ev.get("tool_calls") or []:
            if isinstance(tool, str):
                label, _, _, is_v = _extract_mcp_or_tool_label(tool, {}, workspace_root)
                if label:
                    _add_unique(tools_invoked, label, limit=32)
                    if is_v:
                        _add_unique(verification_signals, label, limit=12)
            elif isinstance(tool, Mapping):
                label, s_r, t_p, is_v = _extract_mcp_or_tool_label(
                    str(tool.get("name") or ""),
                    tool.get("input") or tool.get("arguments"),
                    workspace_root,
                )
                if label:
                    _add_unique(tools_invoked, label, limit=32)
                    if is_v:
                        _add_unique(verification_signals, label, limit=12)
                for sr in s_r:
                    _add_unique(skills_read, sr, limit=24)
                for tp in t_p:
                    pat = _to_touched_pattern(tp)
                    if pat:
                        _add_unique(touched_patterns, pat, limit=24)
        for path_str in ev.get("files") or ev.get("modified_files") or []:
            if isinstance(path_str, str):
                rel = _normalize_repo_rel(path_str, workspace_root)
                if rel:
                    if _is_skill_or_rule_path(rel):
                        _add_unique(skills_read, rel, limit=24)
                    else:
                        pat = _to_touched_pattern(rel)
                        if pat:
                            _add_unique(touched_patterns, pat, limit=24)

    if not user_turns and not tools_invoked:
        return None
    user_goal = " | ".join(user_turns[:2] + (user_turns[-1:] if len(user_turns) > 2 else []))[:1200]
    return SessionWorkflowTrace(
        session_key=session_key or sha256_text(f"{agent_name}:{user_goal[:120]}")[-16:],
        workspace_id=workspace_id,
        project_id=project_id,
        agent_name=canonical_agent_name(agent_name),
        occurred_at=latest_ts or now_iso(),
        user_goal=user_goal,
        skills_and_rules_read=skills_read,
        tools_invoked=tools_invoked,
        touched_patterns=touched_patterns,
        human_corrections=human_corrections,
        user_directives=user_directives,
        verification_signals=verification_signals,
        key_exchanges=key_exchanges,
        turn_count=len(user_turns),
    )


def _discover_antigravity_transcripts(
    workspace: WorkspaceRecord,
    *,
    cutoff_epoch: float,
    limit: int,
) -> list[tuple[float, Path]]:
    """Scan local ~/.gemini/antigravity/brain transcripts scoped to this workspace."""

    brain_dir = Path.home() / ".gemini" / "antigravity" / "brain"
    if not brain_dir.is_dir():
        return []
    ws_tokens: list[str] = []
    if workspace.root_path:
        root_str = str(Path(workspace.root_path).resolve()).casefold()
        ws_tokens.append(root_str)
        ws_tokens.append(root_str.replace("\\", "/"))
        ws_tokens.append(root_str.replace("\\", "\\\\"))
        name = Path(workspace.root_path).name.casefold()
        if len(name) >= 4:
            ws_tokens.append(name)
    if workspace.workspace_id and len(workspace.workspace_id) >= 4:
        ws_tokens.append(workspace.workspace_id.casefold())
    ws_tokens = [t for t in dict.fromkeys(ws_tokens) if t]
    if not ws_tokens:
        return []

    matches: list[tuple[float, Path]] = []
    for tp in brain_dir.glob("*/.system_generated/logs/transcript.jsonl"):
        try:
            st = tp.stat()
            if st.st_mtime < cutoff_epoch or st.st_size < 500:
                continue
            with tp.open("r", encoding="utf-8", errors="replace") as f:
                head = f.read(24000).casefold()
            if any(tok in head for tok in ws_tokens):
                matches.append((st.st_mtime, tp))
        except OSError:
            continue
    matches.sort(key=lambda item: item[0], reverse=True)
    return matches[: max(1, int(limit))]


def discover_workspace_transcript_files(
    workspace: WorkspaceRecord,
    *,
    lookback_days: int = 14,
    limit: int = 40,
    resolver_registry: AgentHistoryResolverRegistry | None = None,
) -> list[tuple[str, Path]]:
    """Find recent JSONL transcripts across Codex / Claude / Cursor / Antigravity."""

    registry = resolver_registry or AgentHistoryResolverRegistry()
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max(1, int(lookback_days)))
    since = cutoff_dt.isoformat(timespec="seconds")
    inventory = registry.inventory(
        workspace,
        history_since_at=since,
        source_limit=max(1, min(int(limit), 100)),
    )
    candidates: list[tuple[float, str, Path]] = []
    seen: set[str] = set()
    seen_antigravity_dirs: set[str] = set()
    for src in inventory.sources:
        raw_path = str(getattr(src, "locator", "") or getattr(src, "path", "") or "").strip()
        if not raw_path:
            continue
        p = Path(raw_path)
        if not p.is_file():
            continue
        key = str(p.resolve()).casefold()
        if key in seen:
            continue
        seen.add(key)
        agent_val = str(getattr(src, "agent_name", "codex") or "codex")
        if agent_val == "antigravity" and p.name in {"transcript.jsonl", "transcript_full.jsonl"}:
            seen_antigravity_dirs.add(str(p.parent.resolve()).casefold())
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((mtime, agent_val, p))

    # Also include Antigravity native transcripts matching this workspace
    for mtime, p in _discover_antigravity_transcripts(
        workspace,
        cutoff_epoch=cutoff_dt.timestamp(),
        limit=max(1, int(limit)),
    ):
        key = str(p.resolve()).casefold()
        dir_key = str(p.parent.resolve()).casefold()
        if key in seen or dir_key in seen_antigravity_dirs:
            continue
        seen.add(key)
        seen_antigravity_dirs.add(dir_key)
        candidates.append((mtime, "antigravity", p))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [(agent, path) for _, agent, path in candidates[: max(1, int(limit))]]


__all__ = [
    "INTERNAL_LLM_MARKER",
    "discover_workspace_transcript_files",
    "extract_trace_from_inbox_events",
    "extract_trace_from_jsonl",
]
