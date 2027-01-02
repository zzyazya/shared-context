from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Mapping, Sequence

from ..contracts.llm_transport import is_cli_sandbox_path
from .agent_launcher import CODEX_UUID_PATTERN, codex_sessions_root
from .antigravity_transcript import antigravity_data_roots, visible_prompt

_NATIVE_RESUME_AGENTS = frozenset({"codex", "claude-code", "codemaker"})
_SKIP_USER_PREFIXES = (
    "<environment_context>",
    "<permissions",
    "# AGENTS.md",
    "<INSTRUCTIONS>",
    "<collaboration_mode>",
    "<turn_aborted>",
)


def _norm_path_key(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return str(Path(text).expanduser().resolve()).casefold()
    except (OSError, RuntimeError, ValueError):
        return text.replace("/", "\\").rstrip("\\").casefold()


def _format_local_time(epoch: float) -> str:
    if not epoch or epoch <= 0:
        return ""
    try:
        return datetime.fromtimestamp(epoch).strftime("%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _parse_iso_epoch(raw: Any) -> float:
    text = str(raw or "").strip()
    if not text:
        return 0.0
    try:
        if text.isdigit():
            val = float(text)
            return val / 1000.0 if val > 1e12 else val
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, OSError, OverflowError):
        return 0.0


def _clean_single_line(text: str, limit: int = 84) -> str:
    compact = " ".join(str(text or "").split()).strip()
    if not compact:
        return ""
    if len(compact) <= limit:
        return compact
    return compact[: max(1, limit - 1)].rstrip() + "…"


def _is_meaningful_user_text(text: str) -> bool:
    clean = str(text or "").strip()
    if not clean:
        return False
    return not any(clean.startswith(prefix) for prefix in _SKIP_USER_PREFIXES)


def _strip_prompt_banner(text: str) -> str:
    clean = str(text or "").strip()
    if clean.startswith("[@shared-context"):
        lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
        if len(lines) > 1:
            return " ".join(lines[1:])
    return clean


def _workspace_lookup(workspaces: Sequence[Any]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for ws in workspaces or ():
        if isinstance(ws, Mapping):
            root = str(ws.get("root_path") or ws.get("workspace_path") or "").strip()
            wid = str(ws.get("workspace_id") or "").strip()
            name = str(ws.get("display_name") or ws.get("project_name") or wid or "").strip()
        else:
            root = str(getattr(ws, "root_path", "") or getattr(ws, "workspace_path", "") or "").strip()
            wid = str(getattr(ws, "workspace_id", "") or "").strip()
            name = str(getattr(ws, "display_name", "") or wid or "").strip()
        if not root:
            continue
        norm = _norm_path_key(root)
        if not norm:
            continue
        items.append(
            {
                "workspace_id": wid,
                "workspace_name": name or Path(root).name,
                "root_path": root,
                "norm_key": norm,
            }
        )
    # Longest path first so nested workspaces match most specific root
    items.sort(key=lambda item: len(item["norm_key"]), reverse=True)
    return items


def _match_workspace(
    cwd: str,
    ws_index: list[dict[str, str]],
) -> tuple[str, str, str]:
    norm_cwd = _norm_path_key(cwd)
    if not norm_cwd:
        return "", "", ""
    for item in ws_index:
        root_key = item["norm_key"]
        if norm_cwd == root_key or norm_cwd.startswith(root_key + "\\") or norm_cwd.startswith(root_key + "/"):
            return item["workspace_id"], item["workspace_name"], item["root_path"]
    return "", Path(cwd).name if cwd else "", cwd


def _extract_codex_message_text(payload: Mapping[str, Any]) -> str:
    content = payload.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for chunk in content:
            if not isinstance(chunk, Mapping):
                continue
            if chunk.get("type") in {"input_text", "output_text", "text", None}:
                txt = str(chunk.get("text") or "").strip()
                if txt:
                    parts.append(txt)
        return "\n".join(parts).strip()
    return ""


def _read_codex_index(sessions_root: Path) -> dict[str, dict[str, Any]]:
    index_path = sessions_root.parent / "session_index.jsonl"
    result: dict[str, dict[str, Any]] = {}
    if not index_path.is_file():
        return result
    try:
        lines = index_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return result
    for line in lines[-600:]:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "").strip()
        if not sid:
            continue
        result[sid] = {
            "thread_name": str(item.get("thread_name") or "").strip(),
            "updated_at": str(item.get("updated_at") or "").strip(),
            "updated_epoch": _parse_iso_epoch(item.get("updated_at")),
        }
    return result


def _scan_codex_sessions(
    ws_index: list[dict[str, str]],
    *,
    sessions_root: Path | None = None,
    limit: int = 25,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    root = sessions_root or codex_sessions_root()
    if not root.is_dir():
        return []
    index_map = _read_codex_index(root)
    try:
        files = sorted(
            (p for p in root.rglob("*.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    scan_cap = max(60, limit * 3)
    for path in files[:scan_cap]:
        try:
            stat = path.stat()
        except OSError:
            continue
        m = CODEX_UUID_PATTERN.search(path.name)
        sid = m.group(1) if m else ""
        cwd = ""
        first_user = ""
        try:
            with path.open("rb") as fh:
                head_bytes = fh.read(48 * 1024)
            head_text = head_bytes.decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in head_text.splitlines()[:120]:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            etype = str(ev.get("type") or "")
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            if etype == "session_meta":
                if not sid:
                    sid = str(payload.get("id") or "").strip()
                if not cwd:
                    cwd = str(payload.get("cwd") or "").strip()
            elif not first_user and etype == "event_msg" and payload.get("type") == "user_message":
                msg = str(payload.get("message") or "").strip()
                if _is_meaningful_user_text(msg):
                    first_user = msg
            elif not first_user and etype == "response_item" and payload.get("role") == "user":
                msg = _extract_codex_message_text(payload)
                if _is_meaningful_user_text(msg):
                    first_user = msg
            if sid and cwd and first_user:
                break
        if not sid or sid in seen_ids:
            continue
        if cwd:
            try:
                if is_cli_sandbox_path(Path(cwd), home):
                    continue
            except (OSError, ValueError):
                pass
        idx_entry = index_map.get(sid) or {}
        title = _clean_single_line(
            idx_entry.get("thread_name") or _strip_prompt_banner(first_user) or f"Codex 会话 {sid[:8]}",
            limit=76,
        )
        preview = _clean_single_line(_strip_prompt_banner(first_user), limit=120)
        ws_id, ws_name, matched_root = _match_workspace(cwd, ws_index)
        updated_epoch = max(float(stat.st_mtime), float(idx_entry.get("updated_epoch") or 0.0))
        seen_ids.add(sid)
        results.append(
            {
                "session_id": sid,
                "agent": "codex",
                "title": title,
                "preview": preview,
                "workspace_path": matched_root or cwd,
                "workspace_id": ws_id,
                "workspace_name": ws_name,
                "updated_at": _format_local_time(updated_epoch),
                "updated_epoch": int(updated_epoch),
                "supports_native_resume": True,
                "transcript_path": str(path),
            }
        )
        if len(results) >= limit:
            break
    results.sort(key=lambda item: item["updated_epoch"], reverse=True)
    return results[:limit]


def _scan_claude_sessions(
    ws_index: list[dict[str, str]],
    *,
    projects_root: Path | None = None,
    limit: int = 25,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    raw_env = os.environ.get("SHARED_CONTEXT_CLAUDE_PROJECTS_ROOT", "").strip()
    root = projects_root or (Path(raw_env).expanduser() if raw_env else (Path.home() / ".claude" / "projects"))
    if not root.is_dir():
        return []
    try:
        files = sorted(
            (p for p in root.rglob("*.jsonl") if p.is_file() and "subagents" not in p.parts),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for path in files[: max(50, limit * 3)]:
        try:
            stat = path.stat()
        except OSError:
            continue
        sid = path.stem
        cwd = ""
        first_user = ""
        try:
            with path.open("rb") as fh:
                head = fh.read(48 * 1024).decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in head.splitlines()[:80]:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("sessionId"):
                sid = str(ev["sessionId"]).strip()
            if not cwd and ev.get("cwd"):
                cwd = str(ev["cwd"]).strip()
            if not first_user and ev.get("type") == "user":
                msg = ev.get("message")
                if isinstance(msg, dict):
                    content = msg.get("content")
                    if isinstance(content, str):
                        cand = content.strip()
                    elif isinstance(content, list):
                        cand = " ".join(
                            str(chunk.get("text") or "")
                            for chunk in content
                            if isinstance(chunk, dict) and chunk.get("type") in {"text", "input_text", None}
                        ).strip()
                    else:
                        cand = ""
                    if _is_meaningful_user_text(cand):
                        first_user = cand
            if sid and cwd and first_user:
                break
        if not sid or sid in seen_ids:
            continue
        if cwd:
            try:
                if is_cli_sandbox_path(Path(cwd), home):
                    continue
            except (OSError, ValueError):
                pass
        ws_id, ws_name, matched_root = _match_workspace(cwd, ws_index)
        title = _clean_single_line(_strip_prompt_banner(first_user) or f"Claude 会话 {sid[:8]}", limit=76)
        seen_ids.add(sid)
        results.append(
            {
                "session_id": sid,
                "agent": "claude-code",
                "title": title,
                "preview": _clean_single_line(_strip_prompt_banner(first_user), limit=120),
                "workspace_path": matched_root or cwd,
                "workspace_id": ws_id,
                "workspace_name": ws_name,
                "updated_at": _format_local_time(stat.st_mtime),
                "updated_epoch": int(stat.st_mtime),
                "supports_native_resume": True,
                "transcript_path": str(path),
            }
        )
        if len(results) >= limit:
            break
    results.sort(key=lambda item: item["updated_epoch"], reverse=True)
    return results[:limit]


def _scan_codemaker_sessions(
    ws_index: list[dict[str, str]],
    *,
    codemaker_root: Path | None = None,
    limit: int = 25,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    raw_env = os.environ.get("SHARED_CONTEXT_CODEMAKER_ROOT", "").strip()
    root = codemaker_root or (Path(raw_env).expanduser() if raw_env else (Path.home() / ".codemaker"))
    if not root.is_dir():
        return []
    raw_entries: dict[str, dict[str, Any]] = {}

    db_path = root / "agent-client" / "data" / "workbench" / "sessions.sqlite3"
    if db_path.is_file():
        try:
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0) as con:
                rows = con.execute(
                    "SELECT chat_id, updated_at, row_json FROM sessions "
                    "WHERE deleted = 0 ORDER BY updated_at DESC LIMIT ?",
                    (max(40, limit * 2),),
                ).fetchall()
            for chat_id, updated_raw, row_json in rows:
                try:
                    row = json.loads(str(row_json or "{}"))
                except ValueError:
                    row = {}
                if not isinstance(row, dict):
                    row = {}
                sid = str(row.get("session_id") or chat_id or "").strip()
                if not sid:
                    continue
                raw_entries[sid] = {
                    "session_id": sid,
                    "title": str(row.get("title") or "").strip(),
                    "workdir": str(row.get("workdir") or row.get("cwd") or "").strip(),
                    "updated_epoch": _parse_iso_epoch(row.get("updated_at") or updated_raw),
                    "agent_impl": str(row.get("agent_impl") or "").strip().upper(),
                }
        except sqlite3.Error:
            pass

    session_map = root / "agent-client" / "data" / "cache" / "session_map.json"
    if session_map.is_file():
        try:
            parsed = json.loads(session_map.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            parsed = {}
        if isinstance(parsed, dict):
            for key, item in parsed.items():
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("session_id") or key or "").strip()
                if not sid:
                    continue
                ep = _parse_iso_epoch(item.get("updated_at") or item.get("updatedAt"))
                existing = raw_entries.get(sid)
                if existing is None or ep >= existing["updated_epoch"]:
                    raw_entries[sid] = {
                        "session_id": sid,
                        "title": str(item.get("title") or "").strip(),
                        "workdir": str(item.get("workdir") or item.get("cwd") or "").strip(),
                        "updated_epoch": ep or (existing["updated_epoch"] if existing else 0.0),
                        "agent_impl": str(item.get("agent_impl") or "").strip().upper(),
                    }

    results: list[dict[str, Any]] = []
    for entry in sorted(raw_entries.values(), key=lambda x: x["updated_epoch"], reverse=True):
        if entry["agent_impl"] and entry["agent_impl"] not in {"CODEMAKER", "PI_AGENT", ""}:
            continue
        cwd = entry["workdir"]
        if cwd:
            try:
                if is_cli_sandbox_path(Path(cwd), home):
                    continue
            except (OSError, ValueError):
                pass
        ws_id, ws_name, matched_root = _match_workspace(cwd, ws_index)
        title = _clean_single_line(entry["title"] or f"CodeMaker 会话 {entry['session_id'][:10]}", limit=76)
        results.append(
            {
                "session_id": entry["session_id"],
                "agent": "codemaker",
                "title": title,
                "preview": title,
                "workspace_path": matched_root or cwd,
                "workspace_id": ws_id,
                "workspace_name": ws_name,
                "updated_at": _format_local_time(entry["updated_epoch"]),
                "updated_epoch": int(entry["updated_epoch"]),
                "supports_native_resume": True,
                "transcript_path": "",
            }
        )
        if len(results) >= limit:
            break
    return results


def _scan_antigravity_sessions(
    ws_index: list[dict[str, str]],
    *,
    limit: int = 25,
) -> list[dict[str, Any]]:
    candidates: list[tuple[float, str, Path]] = []
    seen_ids: set[str] = set()
    for root in antigravity_data_roots():
        brain_dir = root / "brain"
        if not brain_dir.is_dir():
            continue
        try:
            for item in brain_dir.iterdir():
                if not item.is_dir() or item.name in seen_ids:
                    continue
                if CODEX_UUID_PATTERN.fullmatch(item.name) is None:
                    continue
                tpath = item / ".system_generated" / "logs" / "transcript.jsonl"
                if not tpath.is_file():
                    continue
                try:
                    mtime = tpath.stat().st_mtime
                except OSError:
                    continue
                seen_ids.add(item.name)
                candidates.append((mtime, item.name, tpath))
        except OSError:
            continue

    candidates.sort(key=lambda row: row[0], reverse=True)
    results: list[dict[str, Any]] = []
    for mtime, sid, tpath in candidates[: max(35, limit * 2)]:
        first_user = ""
        last_user = ""
        detected_ws_id = ""
        detected_ws_name = ""
        detected_ws_path = ""
        try:
            with tpath.open("rb") as fh:
                head = fh.read(96 * 1024).decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in head.splitlines()[:120]:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "USER_INPUT" and ev.get("source") == "USER_EXPLICIT":
                content = visible_prompt(str(ev.get("content") or ""))
                if _is_meaningful_user_text(content):
                    if not first_user:
                        first_user = content
                    last_user = content
            if not detected_ws_path:
                raw_text = str(ev.get("content") or "").casefold()
                if raw_text:
                    for ws in ws_index:
                        if ws["norm_key"] in raw_text or ws["norm_key"].replace("\\", "/") in raw_text:
                            detected_ws_id = ws["workspace_id"]
                            detected_ws_name = ws["workspace_name"]
                            detected_ws_path = ws["root_path"]
                            break
        if not first_user:
            continue
        results.append(
            {
                "session_id": sid,
                "agent": "antigravity",
                "title": _clean_single_line(_strip_prompt_banner(first_user), limit=76),
                "preview": _clean_single_line(_strip_prompt_banner(last_user or first_user), limit=120),
                "workspace_path": detected_ws_path,
                "workspace_id": detected_ws_id,
                "workspace_name": detected_ws_name,
                "updated_at": _format_local_time(mtime),
                "updated_epoch": int(mtime),
                "supports_native_resume": False,
                "transcript_path": str(tpath),
            }
        )
        if len(results) >= limit:
            break
    return results


def list_recent_agent_sessions(
    agent: str,
    *,
    workspaces: Sequence[Any] = (),
    workspace_path: str = "",
    limit: int = 20,
    home: Path | None = None,
    codex_root: Path | None = None,
    claude_root: Path | None = None,
    codemaker_root: Path | None = None,
) -> list[dict[str, Any]]:
    """List recent local Agent chat sessions for Quick Launch selection."""

    clean_agent = str(agent or "codex").strip().casefold()
    cap = max(1, min(50, int(limit or 20)))
    ws_index = _workspace_lookup(workspaces)
    if clean_agent == "codex":
        items = _scan_codex_sessions(ws_index, sessions_root=codex_root, limit=cap, home=home)
    elif clean_agent == "claude-code":
        items = _scan_claude_sessions(ws_index, projects_root=claude_root, limit=cap, home=home)
    elif clean_agent == "codemaker":
        items = _scan_codemaker_sessions(ws_index, codemaker_root=codemaker_root, limit=cap, home=home)
    elif clean_agent == "antigravity":
        items = _scan_antigravity_sessions(ws_index, limit=cap)
    else:
        combined: list[dict[str, Any]] = []
        per_agent = max(6, cap // 2)
        combined.extend(_scan_codex_sessions(ws_index, sessions_root=codex_root, limit=per_agent, home=home))
        combined.extend(_scan_claude_sessions(ws_index, projects_root=claude_root, limit=per_agent, home=home))
        combined.extend(_scan_codemaker_sessions(ws_index, codemaker_root=codemaker_root, limit=per_agent, home=home))
        combined.extend(_scan_antigravity_sessions(ws_index, limit=per_agent))
        combined.sort(key=lambda item: item["updated_epoch"], reverse=True)
        items = combined[:cap]

    norm_filter = _norm_path_key(workspace_path)
    if norm_filter:
        items.sort(
            key=lambda item: (
                0 if _norm_path_key(item.get("workspace_path") or "") == norm_filter else 1,
                -int(item.get("updated_epoch") or 0),
            )
        )
    # Strip internal transcript_path from public API output
    return [
        {k: v for k, v in item.items() if k != "transcript_path"}
        for item in items
    ]


def _read_tail_text(path: Path, max_bytes: int = 256 * 1024) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            offset = max(0, size - max_bytes)
            fh.seek(offset)
            data = fh.read(max_bytes)
        text = data.decode("utf-8", errors="replace")
        if offset > 0:
            nl = text.find("\n")
            if nl >= 0:
                text = text[nl + 1 :]
        return text
    except OSError:
        return ""


def _extract_codex_turns(path: Path) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for line in _read_tail_text(path).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        etype = str(ev.get("type") or "")
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        if etype == "event_msg" and payload.get("type") == "user_message":
            msg = str(payload.get("message") or "").strip()
            if _is_meaningful_user_text(msg):
                turns.append(("user", msg))
        elif etype == "event_msg" and payload.get("type") == "agent_message":
            msg = str(payload.get("message") or "").strip()
            if msg:
                turns.append(("assistant", msg))
        elif etype == "response_item":
            role = str(payload.get("role") or "").strip().lower()
            if role in {"user", "assistant"}:
                msg = _extract_codex_message_text(payload)
                if msg and (role == "assistant" or _is_meaningful_user_text(msg)):
                    turns.append((role, msg))
    return turns


def _extract_claude_turns(path: Path) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for line in _read_tail_text(path).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        role = str(ev.get("type") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        msg = ev.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            text = "\n".join(
                str(chunk.get("text") or "").strip()
                for chunk in content
                if isinstance(chunk, dict) and chunk.get("type") in {"text", "input_text", "output_text", None}
                and str(chunk.get("text") or "").strip()
            ).strip()
        else:
            text = ""
        if text and (role == "assistant" or _is_meaningful_user_text(text)):
            turns.append((role, text))
    return turns


def _extract_antigravity_turns(path: Path) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for line in _read_tail_text(path).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("type") or "")
        source = str(ev.get("source") or "")
        if kind == "USER_INPUT" and source == "USER_EXPLICIT":
            text = visible_prompt(str(ev.get("content") or ""))
            if _is_meaningful_user_text(text):
                turns.append(("user", text))
        elif kind == "PLANNER_RESPONSE" and source == "MODEL" and not ev.get("tool_calls"):
            text = str(ev.get("content") or "").strip()
            if text:
                turns.append(("assistant", text))
    return turns


def resolve_local_session_detail(
    agent: str,
    session_id: str,
    *,
    workspaces: Sequence[Any] = (),
    home: Path | None = None,
    codex_root: Path | None = None,
    claude_root: Path | None = None,
    codemaker_root: Path | None = None,
) -> dict[str, Any] | None:
    """Locate one local session by (agent, session_id), returning metadata + transcript path."""

    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return None
    clean_agent = str(agent or "").strip().casefold()
    ws_index = _workspace_lookup(workspaces)
    search_agents = (
        [clean_agent]
        if clean_agent in {"codex", "claude-code", "codemaker", "antigravity"}
        else ["codex", "claude-code", "codemaker", "antigravity"]
    )
    for ag in search_agents:
        if ag == "codex":
            candidates = _scan_codex_sessions(ws_index, sessions_root=codex_root, limit=60, home=home)
        elif ag == "claude-code":
            candidates = _scan_claude_sessions(ws_index, projects_root=claude_root, limit=60, home=home)
        elif ag == "codemaker":
            candidates = _scan_codemaker_sessions(ws_index, codemaker_root=codemaker_root, limit=60, home=home)
        else:
            candidates = _scan_antigravity_sessions(ws_index, limit=40)
        for item in candidates:
            if item["session_id"] == clean_sid:
                return item
    return None


def extract_session_context_excerpt(
    agent: str,
    session_id: str,
    *,
    workspaces: Sequence[Any] = (),
    max_chars: int = 1200,
    home: Path | None = None,
    codex_root: Path | None = None,
    claude_root: Path | None = None,
    codemaker_root: Path | None = None,
) -> dict[str, Any]:
    """Build a bounded local-only conversation excerpt for non-resuming agents/clipboard."""

    detail = resolve_local_session_detail(
        agent,
        session_id,
        workspaces=workspaces,
        home=home,
        codex_root=codex_root,
        claude_root=claude_root,
        codemaker_root=codemaker_root,
    )
    if detail is None:
        return {"found": False, "title": "", "workspace_path": "", "excerpt": ""}

    tpath_str = str(detail.get("transcript_path") or "").strip()
    tpath = Path(tpath_str) if tpath_str else None
    ag = str(detail.get("agent") or "")
    turns: list[tuple[str, str]] = []
    if tpath is not None and tpath.is_file():
        if ag == "codex":
            turns = _extract_codex_turns(tpath)
        elif ag == "claude-code":
            turns = _extract_claude_turns(tpath)
        elif ag == "antigravity":
            turns = _extract_antigravity_turns(tpath)

    # Deduplicate consecutive identical messages and keep recent relevant turns
    deduped: list[tuple[str, str]] = []
    for role, text in turns:
        cleaned = _strip_prompt_banner(text)
        if not cleaned:
            continue
        if deduped and deduped[-1] == (role, cleaned):
            continue
        deduped.append((role, cleaned))

    recent_users = [t for r, t in deduped if r == "user"][-3:]
    last_assistant = next((t for r, t in reversed(deduped) if r == "assistant"), "")

    lines: list[str] = []
    for idx, u in enumerate(recent_users, start=1):
        lines.append(f"- 用户需求 {idx}：{_clean_single_line(u, limit=260)}")
    if last_assistant:
        lines.append(f"- 最新 AI 结论/进展：{_clean_single_line(last_assistant, limit=420)}")
    if not lines and detail.get("title"):
        lines.append(f"- 会话主题：{detail['title']}")

    excerpt = "\n".join(lines)
    if len(excerpt) > max_chars:
        excerpt = excerpt[: max(1, max_chars - 1)].rstrip() + "…"
    return {
        "found": True,
        "agent": ag,
        "session_id": str(detail.get("session_id") or ""),
        "title": str(detail.get("title") or ""),
        "workspace_path": str(detail.get("workspace_path") or ""),
        "workspace_id": str(detail.get("workspace_id") or ""),
        "workspace_name": str(detail.get("workspace_name") or ""),
        "supports_native_resume": bool(detail.get("supports_native_resume", False)),
        "excerpt": excerpt,
    }


__all__ = [
    "extract_session_context_excerpt",
    "list_recent_agent_sessions",
    "resolve_local_session_detail",
]
