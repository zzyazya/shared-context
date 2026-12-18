"""Local policy fence for Native Hook events.

The Host invokes a Hook for lifecycle events, but a lifecycle event is not
itself evidence that shared context is useful.  This module is deliberately
small and local-only: it enforces explicit user controls, keeps a redacted
pause/resume hint, and never opens the Sidecar or a database.  It emits only a
conservative high-confidence pre-admission hint; the Agent still owns semantic
admission from its complete window and creates the formal Assist plan/Ticket.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Mapping

from .agent_identity import canonical_agent_name
from .hook_wire import canonical_hook_event, hook_lifecycle


GATE_SCHEMA = "assist_hook_admission.v1"
GATE_TTL_SECONDS = 24 * 60 * 60
MAX_GATE_BYTES = 16 * 1024
MAX_GATE_STATE_FILES = 256
GATE_PRUNE_SCAN_LIMIT = 512

_EXPLICIT_RE = re.compile(
    r"(?ix)(?:"
    r"@shared[\s_-]*context\b|"
    r"(?:请用|使用|调用|查询|加载|启用|开启|恢复|借助)"
    r".{0,16}(?:共享上下文|shared[\s_-]*context)|"
    r"\b(?:use|query|check|load|enable|resume|activate)\s+"
    r"(?:the\s+)?shared[\s_-]*context\b|"
    r"\bshared[\s_-]*context\s+(?:on|enable|resume|activate)\b"
    r")"
)
_OFF_RE = re.compile(
    r"(?ix)(?:"
    r"(?:@|\b)shared[\s_-]*context\s*"
    r"(?:off|pause|disable|关闭|暂停|停用)|"
    r"(?:不要|不准|禁止|别|无需)"
    r".{0,16}(?:使用|调用|查询|访问|加载|启用|开启)?"
    r".{0,8}(?:共享上下文|shared[\s_-]*context|(?:这个|该|我们的)?插件)|"
    r"(?:共享上下文|shared[\s_-]*context)"
    r".{0,8}(?:不要用|不用|关闭|暂停|停用)|"
    r"(?:不要|不准|禁止|别|无需).{0,8}(?:调用|使用)?(?:任何)?工具|"
    r"(?:只|仅)(?:看|读取|使用|依据|根据)"
    r".{0,12}(?:本地(?:代码|文件|内容)?|当前项目(?:代码|文件)|"
    r"我(?:贴|给|提供)的?(?:文本|内容|材料|信息))|"
    r"\b(?:do\s+not|don't|dont|never)\s+"
    r"(?:use|call|query|access|load)?\s*"
    r"(?:the\s+)?(?:shared[\s_-]*context|plugin|tools?)\b|"
    r"\b(?:local[\s_-]*only|no[\s_-]*tools?|"
    r"use\s+only\s+(?:the\s+)?(?:provided|pasted)\s+"
    r"(?:text|content|material|information))\b"
    r")"
)

# Emit a hint only when both halves are present: a current/authoritative
# project-work object and several work-state facts. This is a bounded safety
# net, not a keyword trigger for ordinary development.
_WORK_STATE_SCOPE_RE = re.compile(
    r"(?:current\s+head|feature\s+progress|"
    r"当前(?:项目|工程|工作区)?(?:的)?(?:真实|权威)?(?:状态|进展|进度)|"
    r"项目(?:当前)?(?:状态|进展|进度)|功能(?:当前)?(?:状态|进展|进度)|"
    r"工作包|依赖链|work[-\s]?package|feature\s+status)",
    re.IGNORECASE,
)
_WORK_STATE_CURRENT_RE = re.compile(
    r"(?:当前|现在|真实|权威|正式|current|actual|authoritative|official)",
    re.IGNORECASE,
)
_WORK_STATE_FACT_RE = re.compile(
    r"(?:实现|进展|进度|状态|缺口|还缺|未完成|依赖|阻塞|验证|验收|完成|"
    r"implemented|implementation|progress|status|missing|dependency|"
    r"blocker|verification|acceptance|complete|completion)",
    re.IGNORECASE,
)
@dataclass(frozen=True)
class AdmissionDecision:
    state: str
    reason: str
    window_key: str
    semantic_hint: str = "none"


def _text_signal(payload: Mapping[str, Any]) -> str:
    values: list[str] = []
    # Never persist this value; it exists only for this local decision.
    for key in ("prompt", "user_prompt", "text", "input", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            values.append(value[:16_384])
    return " ".join(values)


def _identity(payload: Mapping[str, Any], workspace_path: str) -> str:
    values = []
    for key in (
        "window_id",
        "windowId",
        "conversation_id",
        "conversationId",
        "session_id",
        "sessionId",
        "thread_id",
        "threadId",
    ):
        value = payload.get(key)
        if value is not None and str(value).strip():
            values.append(f"{key}:{str(value).strip()[:512]}")
    if not values:
        values.append(f"workspace:{os.path.abspath(workspace_path or os.getcwd())}")
    return "|".join(values)


def window_key(
    agent_name: str,
    payload: Mapping[str, Any],
    workspace_path: str,
) -> str:
    seed = f"{canonical_agent_name(agent_name)}:{_identity(payload, workspace_path)}"
    return hashlib.sha256(seed.encode("utf-8", errors="replace")).hexdigest()


def _state_path(home: str, key: str) -> Path:
    root = Path(home or os.path.join(os.path.expanduser("~"), ".shared-context"))
    return root / "runtime" / "hook-gate" / f"{key}.json"


def _read_state(path: Path, now: float) -> dict[str, Any]:
    try:
        if path.stat().st_size > MAX_GATE_BYTES:
            return {}
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return {}
    if not isinstance(value, dict) or value.get("schema") != GATE_SCHEMA:
        return {}
    try:
        updated = float(value.get("updated_at", 0))
    except (TypeError, ValueError):
        return {}
    if updated <= 0 or now - updated > GATE_TTL_SECONDS:
        return {}
    return value


def _write_state(path: Path, state: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(dict(state), ensure_ascii=False, separators=(",", ":"))
    fd, temporary = tempfile.mkstemp(
        prefix=".gate-", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _prune_gate_states(
    directory: Path,
    now: float,
    *,
    scan_limit: int = GATE_PRUNE_SCAN_LIMIT,
    max_files: int = MAX_GATE_STATE_FILES,
) -> None:
    """Bound stale cleanup and keep abandoned window hints from accumulating."""

    candidates: list[tuple[float, str]] = []
    try:
        entries = os.scandir(directory)
    except OSError:
        return
    with entries:
        for index, entry in enumerate(entries):
            if index >= scan_limit:
                break
            if not entry.is_file() or not entry.name.endswith(".json"):
                continue
            try:
                candidates.append((entry.stat().st_mtime, entry.path))
            except OSError:
                continue
    survivors: list[tuple[float, str]] = []
    for modified_at, entry_path in candidates:
        if now - modified_at > GATE_TTL_SECONDS:
            try:
                os.unlink(entry_path)
            except OSError:
                pass
        else:
            survivors.append((modified_at, entry_path))
    overflow = max(0, len(survivors) - max_files)
    for _modified_at, entry_path in sorted(survivors)[:overflow]:
        try:
            os.unlink(entry_path)
        except OSError:
            continue


def _persist(path: Path, key: str, state: str, now: float, reason: str) -> None:
    # Keep the cold Hook import path minimal; durable locking is needed only
    # when an admitted window actually changes its local hint.
    from .contracts.storage import process_file_lock

    lock_path = path.parent / "gate-state.lock"
    try:
        with process_file_lock(lock_path, timeout=0.25):
            current = _read_state(path, now)
            try:
                current_updated_at = float(current.get("updated_at", 0))
            except (TypeError, ValueError):
                current_updated_at = 0.0
            if current_updated_at > now:
                return
            _write_state(
                path,
                {
                    **current,
                    "schema": GATE_SCHEMA,
                    "window_key": key,
                    "state": state,
                    "reason": reason[:96],
                    "updated_at": now,
                },
            )
            _prune_gate_states(path.parent, now)
    except (OSError, TimeoutError):
        # Admission state is a bounded optimization hint, not authority.  A
        # busy or unavailable local state file must never block the Host turn.
        return


def claim_conversation_instruction(home: str, key: str, revision: str) -> bool:
    from .contracts.storage import process_file_lock

    path = _state_path(home, key)
    try:
        with process_file_lock(path.parent / "gate-state.lock", timeout=0.25):
            timestamp = time.time()
            current = _read_state(path, timestamp)
            if current.get("state") == "paused" or current.get("instruction_revision") == revision:
                return False
            _write_state(path, {
                **current,
                "schema": GATE_SCHEMA,
                "window_key": key,
                "state": "cold",
                "updated_at": timestamp,
                "instruction_revision": revision,
            })
            _prune_gate_states(path.parent, timestamp)
            return True
    except (OSError, TimeoutError):
        return False


def high_confidence_work_state_hint(text: str) -> bool:
    """Return a local-only hint for an unmistakable governed work-state ask.

    This never reads a Catalog, creates a task, or persists prompt text. It is
    conservative: a scope marker, a current/authority marker, and at least two
    independent work-state terms are required; an explicit veto always wins.
    """

    normalized = " ".join(str(text or "").split())
    if not normalized or len(normalized) > 16_384:
        return False
    if _OFF_RE.search(normalized):
        return False
    if _WORK_STATE_SCOPE_RE.search(normalized) is None:
        return False
    if _WORK_STATE_CURRENT_RE.search(normalized) is None:
        return False
    facts = {
        match.group(0).lower()
        for match in _WORK_STATE_FACT_RE.finditer(normalized)
    }
    return len(facts) >= 2


def classify_hook(
    *,
    agent_name: str,
    native_hook_event: str,
    native_payload: Mapping[str, Any],
    workspace_path: str,
    home: str = "",
    now: float | None = None,
) -> AdmissionDecision:
    """Classify whether the fixed local Agent contract may be injected.

    The Agent owns semantic admission from its complete window and creates an
    Assist task through MCP only when value exists. This gate persists only an
    explicit user pause; a high-confidence hint is local, non-authoritative,
    and never contacts Sidecar or creates a task.
    """

    agent = canonical_agent_name(agent_name)
    event = canonical_hook_event(native_hook_event)
    lifecycle = hook_lifecycle(agent, native_hook_event)
    payload = native_payload if isinstance(native_payload, Mapping) else {}
    key = window_key(agent, payload, workspace_path)
    timestamp = time.time() if now is None else float(now)
    path = _state_path(home, key)
    state = _read_state(path, timestamp)
    current = str(state.get("state", "cold"))
    text = _text_signal(payload)
    explicit_off = bool(_OFF_RE.search(text))
    explicit = bool(_EXPLICIT_RE.search(text))
    semantic_hint = (
        "work_state" if high_confidence_work_state_hint(text) else "none"
    )

    if explicit_off:
        _persist(path, key, "paused", timestamp, "explicit_pause")
        return AdmissionDecision("paused", "explicit_pause", key, "none")

    if lifecycle == "turn_start" and event in {
        "sessionstart",
        "beforesubmitprompt",
        "userpromptsubmit",
        "preinvocation",
    }:
        if current == "paused" and explicit:
            _persist(path, key, "cold", timestamp, "explicit_resume")
            return AdmissionDecision(
                "cold",
                "explicit_resume",
                key,
                semantic_hint,
            )
        if current == "paused":
            return AdmissionDecision(
                "paused",
                "explicit_pause_active",
                key,
                "none",
            )
        return AdmissionDecision(
            "cold",
            (
                "agent_semantic_admission"
                if explicit
                else "no_shared_context_signal"
            ),
            key,
            semantic_hint,
        )

    if lifecycle == "stop":
        return AdmissionDecision(
            "paused" if current == "paused" else "cold",
            "no_hook_owned_task",
            key,
            "none",
        )

    # SessionEnd and observable events are not Assist checkpoints.  They are
    # intentionally suppressed by the local gate; the formal installer
    # does not register high-frequency Codex tool events anymore.
    return AdmissionDecision(
        "paused" if current == "paused" else "cold",
        "lifecycle_not_admitted",
        key,
        "none",
    )


__all__ = [
    "AdmissionDecision",
    "GATE_SCHEMA",
    "classify_hook",
    "high_confidence_work_state_hint",
    "window_key",
]
