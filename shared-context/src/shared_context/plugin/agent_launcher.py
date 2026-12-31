from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from ..contracts.audit import AuditLog
from ..contracts.llm_transport import (
    codex_bypass_hook_trust_support,
    codex_executable,
    codex_no_daemon_support,
    is_cli_sandbox_path,
)
from ..contracts.paths import ContextPaths
from ..contracts.utils import now_iso
from ..contracts.work_intent import (
    COLLABORATION_INBOUND_PREFIX,
    COLLABORATION_REPLY_PREFIX,
    FORBIDDEN_COLLABORATION_CLI_FLAGS,
    QUICK_LAUNCH_PROMPT_PREFIX,
    normalize_cli_permission_mode,
)
from ..contracts.conflict_review import INTERNAL_CONFLICT_REVIEW_MARKER
from .collaboration_state import CollaborationLocalStore


CODEX_UUID_PATTERN = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def validate_collaboration_prompt_attribution(prompt_text: str) -> None:
    """Enforce mandatory attribution prefix on every cross-endpoint prompt."""

    stripped = str(prompt_text or "").lstrip()
    if not (
        stripped.startswith(COLLABORATION_INBOUND_PREFIX)
        or stripped.startswith(COLLABORATION_REPLY_PREFIX)
        or stripped.startswith(INTERNAL_CONFLICT_REVIEW_MARKER)
        or stripped.startswith(QUICK_LAUNCH_PROMPT_PREFIX)
    ):
        raise ValueError("collaboration_prompt_missing_attribution_prefix")


def validate_collaboration_cli_command(
    argv: list[str],
    *,
    working_dir: Path,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> None:
    """Enforce history-persisted, non-ephemeral, real-workspace CLI execution.

    Cross-endpoint collaboration sessions MUST persist into the local agent's
    chat history for full user visibility and auditability.
    """

    lowered = [str(part).strip().casefold() for part in argv]
    for forbidden in FORBIDDEN_COLLABORATION_CLI_FLAGS:
        if any(item == forbidden or item.startswith(forbidden + "=") for item in lowered):
            raise ValueError(f"collaboration_cli_forbidden_flag:{forbidden}")
    if is_cli_sandbox_path(working_dir, home):
        raise ValueError("collaboration_cli_sandbox_workspace_forbidden")
    if env is not None:
        raw_internal = str(env.get("SHARED_CONTEXT_INTERNAL_LLM_CALL", "")).strip().lower()
        if raw_internal in {"1", "true", "yes"}:
            raise ValueError("collaboration_cli_internal_llm_flag_forbidden")


def build_collaboration_child_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return normal user environment with internal-LLM suppression stripped."""

    env = dict(os.environ if base_env is None else base_env)
    env.pop("SHARED_CONTEXT_INTERNAL_LLM_CALL", None)
    return env


def antigravity_cli_executable(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    configured = str(source.get("SHARED_CONTEXT_ANTIGRAVITY_CLI_BIN", "")).strip()
    if configured and Path(configured).is_file():
        return configured
    found = shutil.which("agy", path=source.get("PATH"))
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "agy.exe",
        Path.home() / ".local" / "bin" / "agy",
    ):
        if candidate.is_file():
            return str(candidate)
    return ""


def antigravity_desktop_executable(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    configured = str(source.get("SHARED_CONTEXT_ANTIGRAVITY_APP_BIN", "")).strip()
    if configured and Path(configured).is_file():
        return configured
    local_app = Path(source.get("LOCALAPPDATA", "") or (Path.home() / "AppData" / "Local"))
    for candidate in (
        local_app / "Programs" / "Antigravity" / "Antigravity.exe",
        local_app / "Antigravity" / "Antigravity.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return ""


def claude_cli_executable(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    configured = str(source.get("SHARED_CONTEXT_CLAUDE_CLI_BIN", "")).strip()
    if configured and Path(configured).is_file():
        return configured
    found = shutil.which("claude", path=source.get("PATH"))
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    return str(candidate) if candidate.is_file() else ""


def codemaker_cli_executable(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    configured = str(source.get("SHARED_CONTEXT_CODEMAKER_CLI_BIN", "")).strip()
    if configured and Path(configured).is_file():
        return configured
    candidate = Path.home() / ".codemaker" / "bin" / ("codemaker.exe" if os.name == "nt" else "codemaker")
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("codemaker", path=source.get("PATH"))
    return found or ""


def detect_available_agents(env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    codex_bin = codex_executable(env)
    agy_cli = antigravity_cli_executable(env)
    agy_app = antigravity_desktop_executable(env)
    claude_bin = claude_cli_executable(env)
    codemaker_bin = codemaker_cli_executable(env)
    return [
        {
            "agent": "codex",
            "label": "Codex",
            "cli_available": bool(codex_bin),
            "cli_path": codex_bin,
            "supports_resume": bool(codex_bin),
            "supports_visible_quick_query": bool(codex_bin),
            "launch_mode": "visible_cli" if codex_bin else "clipboard_only",
        },
        {
            "agent": "antigravity",
            "label": "Antigravity",
            "cli_available": bool(agy_cli),
            "cli_path": agy_cli,
            "app_available": bool(agy_app),
            "app_path": agy_app,
            "supports_resume": False,
            "supports_hook_injection": True,
            "supports_visible_quick_query": bool(agy_cli),
            "launch_mode": (
                "visible_cli"
                if agy_cli
                else "clipboard_and_app"
                if agy_app
                else "clipboard_only"
            ),
        },
        {
            "agent": "claude-code",
            "label": "Claude Code",
            "cli_available": bool(claude_bin),
            "cli_path": claude_bin,
            "supports_resume": bool(claude_bin),
            "supports_visible_quick_query": bool(claude_bin),
            "launch_mode": "visible_cli" if claude_bin else "clipboard_only",
        },
        {
            "agent": "codemaker",
            "label": "CodeMaker",
            "cli_available": bool(codemaker_bin),
            "cli_path": codemaker_bin,
            "supports_resume": bool(codemaker_bin),
            "supports_hook_injection": True,
            "supports_visible_quick_query": bool(codemaker_bin),
            "launch_mode": "visible_cli" if codemaker_bin else "clipboard_only",
        },
    ]


def copy_text_to_clipboard(text: str) -> bool:
    """Copy Unicode text cleanly to the OS clipboard without shell codepage mangling."""

    content = str(text or "")
    if os.name == "nt":
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            user32.OpenClipboard.argtypes = [ctypes.c_void_p]
            user32.OpenClipboard.restype = ctypes.c_int
            user32.EmptyClipboard.argtypes = []
            user32.EmptyClipboard.restype = ctypes.c_int
            user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
            user32.SetClipboardData.restype = ctypes.c_void_p
            user32.CloseClipboard.argtypes = []
            user32.CloseClipboard.restype = ctypes.c_int
            kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
            kernel32.GlobalAlloc.restype = ctypes.c_void_p
            kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalLock.restype = ctypes.c_void_p
            kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalUnlock.restype = ctypes.c_int
            kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
            kernel32.GlobalFree.restype = ctypes.c_void_p

            cf_unicodetext = 13
            gmem_moveable = 0x0002
            data = content.encode("utf-16-le") + b"\x00\x00"
            if not user32.OpenClipboard(None):
                return False
            try:
                user32.EmptyClipboard()
                handle = kernel32.GlobalAlloc(gmem_moveable, len(data))
                if not handle:
                    return False
                locked = kernel32.GlobalLock(handle)
                if not locked:
                    kernel32.GlobalFree(handle)
                    return False
                try:
                    ctypes.memmove(locked, data, len(data))
                finally:
                    kernel32.GlobalUnlock(handle)
                if not user32.SetClipboardData(cf_unicodetext, handle):
                    kernel32.GlobalFree(handle)
                    return False
                return True
            finally:
                user32.CloseClipboard()
        except Exception:
            return False
    for cmd in (["pbcopy"], ["xclip", "-selection", "clipboard"]):
        binary = shutil.which(cmd[0])
        if not binary:
            continue
        try:
            subprocess.run([binary, *cmd[1:]], input=content.encode("utf-8"), check=True, timeout=3)
            return True
        except Exception:
            continue
    return False


def codex_sessions_root(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    codex_home = str(source.get("CODEX_HOME") or "").strip()
    root = Path(codex_home).expanduser() if codex_home else (Path.home() / ".codex")
    return root / "sessions"


def find_latest_codex_session(
    *,
    since_mtime: float = 0.0,
    workspace_path: str = "",
    prompt_marker: str = "",
    sessions_root: Path | None = None,
) -> dict[str, str] | None:
    """Locate the newest persisted Codex session JSONL matching optional filters."""

    root = sessions_root or codex_sessions_root()
    if not root.is_dir():
        return None
    try:
        candidates = sorted(
            (p for p in root.rglob("*.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None
    norm_ws = str(Path(workspace_path).resolve()).casefold() if workspace_path else ""
    norm_ws_escaped = json.dumps(norm_ws)[1:-1] if norm_ws else ""
    for path in candidates[:25]:
        try:
            stat = path.stat()
        except OSError:
            continue
        if since_mtime and stat.st_mtime + 1.0 < since_mtime:
            continue
        match = CODEX_UUID_PATTERN.search(path.name)
        session_id = match.group(1) if match else ""
        matched_ws = not norm_ws
        matched_marker = not prompt_marker
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lowered_text = text.casefold()
        if norm_ws and (norm_ws in lowered_text or norm_ws_escaped in lowered_text):
            matched_ws = True
        if prompt_marker and prompt_marker in text:
            matched_marker = True
        if not session_id:
            m = CODEX_UUID_PATTERN.search(text[:2000])
            if m:
                session_id = m.group(1)
        if matched_ws and matched_marker and session_id:
            return {
                "session_id": session_id,
                "transcript_path": str(path),
            }
    return None


def extract_last_assistant_message_from_codex_jsonl(transcript_path: Path) -> str:
    """Best-effort extraction of the final assistant message from a Codex session JSONL."""

    if not transcript_path.is_file():
        return ""
    last_message = ""
    try:
        for line in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else event
            role = str(payload.get("role") or "").strip().lower()
            event_type = str(event.get("type") or payload.get("type") or "").strip().lower()
            if event_type in {"agent_message", "assistant_message"} and isinstance(payload.get("message"), str):
                text = payload["message"].strip()
                if text:
                    last_message = text
                continue
            if role == "assistant":
                content = payload.get("content")
                if isinstance(content, str) and content.strip():
                    last_message = content.strip()
                elif isinstance(content, list):
                    parts = [
                        str(chunk.get("text") or "").strip()
                        for chunk in content
                        if isinstance(chunk, dict)
                        and chunk.get("type") in {"output_text", "text", None}
                        and str(chunk.get("text") or "").strip()
                    ]
                    if parts:
                        last_message = "\n".join(parts)
    except OSError:
        return ""
    return last_message


def build_agent_cli_argv(
    *,
    agent: str,
    workspace_path: Path,
    prompt_text: str,
    mode: str = "interactive",
    resume_session_id: str = "",
    image_paths: list[str] | None = None,
    reply_output_path: Path | None = None,
    permission_mode: str = "default",
    add_dirs: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[str]:
    """Construct the exact history-persisted CLI argv and validate audit constraints."""

    validate_collaboration_prompt_attribution(prompt_text)
    clean_agent = str(agent or "codex").strip().casefold()
    clean_mode = str(mode or "interactive").strip().casefold()
    clean_perm = normalize_cli_permission_mode(permission_mode, default="default")
    ws = workspace_path.resolve()
    images = [str(p).strip() for p in (image_paths or []) if str(p).strip()]
    extra_dirs: list[str] = []
    seen_dirs: set[str] = {str(ws).casefold()}
    for raw_dir in add_dirs or []:
        text = str(raw_dir or "").strip()
        if not text:
            continue
        resolved = str(Path(text).expanduser().resolve())
        if resolved.casefold() not in seen_dirs:
            seen_dirs.add(resolved.casefold())
            extra_dirs.append(resolved)

    if clean_agent == "codex":
        executable = codex_executable(env)
        if not executable:
            raise FileNotFoundError("codex_cli_missing")
        perm_flags: list[str] = []
        if clean_perm == "full_access":
            perm_flags.append("--dangerously-bypass-approvals-and-sandbox")
            if codex_bypass_hook_trust_support(executable):
                perm_flags.append("--dangerously-bypass-hook-trust")
        if resume_session_id:
            if clean_mode == "quick_query":
                argv = [executable, "exec", "resume", *perm_flags]
                if not (ws / ".git").exists():
                    argv.append("--skip-git-repo-check")
                if reply_output_path is not None:
                    argv.extend(["-o", str(reply_output_path)])
                argv.extend([resume_session_id, prompt_text])
            else:
                argv = [
                    executable,
                    "resume",
                    *perm_flags,
                    "--include-non-interactive",
                    "-C",
                    str(ws),
                ]
                for d in extra_dirs:
                    argv.extend(["--add-dir", d])
                argv.extend([resume_session_id, prompt_text])
        elif clean_mode == "quick_query":
            argv = [executable, "exec", *perm_flags, "-C", str(ws)]
            if not (ws / ".git").exists():
                argv.append("--skip-git-repo-check")
            for d in extra_dirs:
                argv.extend(["--add-dir", d])
            for image in images:
                argv.extend(["-i", image])
            if reply_output_path is not None:
                argv.extend(["-o", str(reply_output_path)])
            argv.append(prompt_text)
        else:
            argv = [executable, *perm_flags, "-C", str(ws)]
            for d in extra_dirs:
                argv.extend(["--add-dir", d])
            for image in images:
                argv.extend(["-i", image])
            argv.append(prompt_text)
        if os.name == "nt" and clean_mode == "interactive" and codex_no_daemon_support(executable):
            argv.insert(1, "--no-daemon")
    elif clean_agent == "claude-code":
        executable = claude_cli_executable(env)
        if not executable:
            raise FileNotFoundError("claude_cli_missing")
        argv = [executable]
        if clean_perm == "full_access":
            argv.append("--dangerously-skip-permissions")
        for d in extra_dirs:
            argv.extend(["--add-dir", d])
        if resume_session_id:
            argv.extend(["--resume", resume_session_id, prompt_text])
        else:
            argv.append(prompt_text)
    elif clean_agent == "codemaker":
        executable = codemaker_cli_executable(env)
        if not executable:
            raise FileNotFoundError("codemaker_cli_missing")
        if clean_mode == "quick_query":
            argv = [executable, "run", "--dir", str(ws)]
            if clean_perm == "full_access":
                argv.append("--auto")
            if resume_session_id:
                argv.extend(["-s", resume_session_id])
            for image in images:
                argv.extend(["-f", image])
            argv.append(prompt_text)
        else:
            argv = [executable, str(ws)]
            if clean_perm == "full_access":
                argv.append("--auto")
            if resume_session_id:
                argv.extend(["-s", resume_session_id])
            argv.extend(["--prompt", prompt_text])
    elif clean_agent == "antigravity":
        executable = antigravity_cli_executable(env)
        if not executable:
            raise FileNotFoundError("antigravity_cli_missing")
        argv = [executable, prompt_text]
    else:
        raise ValueError(f"unsupported_collaboration_agent:{clean_agent}")

    validate_collaboration_cli_command(
        argv,
        working_dir=ws,
        env=build_collaboration_child_env(env),
        home=home,
    )
    return argv


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _build_windows_runner_script(
    *,
    launch_id: str,
    agent: str,
    argv: list[str],
    mode: str,
    workspace_path: Path,
    prompt_file: Path,
    reply_output_file: Path,
    result_file: Path,
    handoff_id: str,
    thread_id: str,
    resume_session_id: str,
    auto_reply_on_exit: bool,
    sidecar_callback_url: str,
    sidecar_token: str,
    audit_prompt_sha256: str,
    permission_mode: str = "default",
    extra_env: Mapping[str, str] | None = None,
) -> str:
    """Generate a UTF-8 PowerShell runner script that keeps the CLI fully visible
    and persists all turns into the agent's standard local chat history."""

    executable = argv[0]
    use_stdin_pipe = agent == "codex" and mode == "quick_query"
    capture_codemaker_reply = agent == "codemaker" and mode == "quick_query"
    parts = [_ps_quote(argument) for argument in argv[1:-1]]
    parts.append("'-'" if use_stdin_pipe else "$promptText")

    callback_block = ""
    if sidecar_callback_url and sidecar_token:
        callback_block = f"""
try {{
    $headers = @{{ 'Authorization' = 'Bearer ' + {_ps_quote(sidecar_token)}; 'Content-Type' = 'application/json; charset=utf-8' }}
    $bodyBytes = [System.Text.Encoding]::UTF8.GetBytes($resultJson)
    Invoke-RestMethod -Method Post -Uri {_ps_quote(sidecar_callback_url)} -Headers $headers -Body $bodyBytes -TimeoutSec 5 | Out-Null
}} catch {{
    Write-Host "[shared-context] 本地状态回报未送达（不影响聊天历史保存）：$($_.Exception.Message)" -ForegroundColor DarkYellow
}}
"""

    extra_env_lines = [
        f"$env:{k} = {_ps_quote(str(v))}"
        for k, v in (extra_env or {}).items()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))
    ]

    return "\n".join(
        [
            "$ErrorActionPreference = 'Continue'",
            "Remove-Item Env:SHARED_CONTEXT_INTERNAL_LLM_CALL -ErrorAction SilentlyContinue",
            *extra_env_lines,
            "try { chcp 65001 | Out-Null } catch {}",
            "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)",
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
            "$OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
            f"Set-Location -LiteralPath {_ps_quote(str(workspace_path))}",
            "Write-Host '============================================================' -ForegroundColor Cyan",
            f"Write-Host ' shared-context 跨端协作终端 ({agent} / {mode})' -ForegroundColor Cyan",
            f"Write-Host ' 协作单号: {handoff_id} | 线程: {thread_id}' -ForegroundColor Gray",
            f"Write-Host ' 工作区  : {workspace_path}' -ForegroundColor Gray",
            (
                "Write-Host ' 权限模式: 全权限免确认 (full_access，无沙箱限制)' -ForegroundColor Yellow"
                if permission_mode == "full_access"
                else "Write-Host ' 权限模式: 默认安全模式 (default)' -ForegroundColor Gray"
            ),
            "Write-Host ' 审计保证: 本次会话完整写入本机 Agent 聊天历史（未跳过持久化）' -ForegroundColor Green",
            "Write-Host '============================================================' -ForegroundColor Cyan",
            "$startedEpoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()",
            f"$promptText = [string][System.IO.File]::ReadAllText({_ps_quote(str(prompt_file))}, [System.Text.Encoding]::UTF8)",
            "$cliArgs = @(" + ", ".join(parts) + ")",
            *(
                [
                    "$capturedLines = @()",
                    f"& {_ps_quote(executable)} @cliArgs | ForEach-Object {{ Write-Host $_; $capturedLines += [string]$_ }}",
                    "$exitCode = $LASTEXITCODE",
                    "if ($capturedLines.Count -gt 0) {",
                    f"    [System.IO.File]::WriteAllText({_ps_quote(str(reply_output_file))}, ($capturedLines -join \"`n\"), [System.Text.UTF8Encoding]::new($false))",
                    "}",
                ]
                if capture_codemaker_reply
                else [
                    (
                        f"$promptText | & {_ps_quote(executable)} @cliArgs"
                        if use_stdin_pipe
                        else f"& {_ps_quote(executable)} @cliArgs"
                    ),
                    "$exitCode = $LASTEXITCODE",
                ]
            ),
            "$replyText = ''",
            f"if (Test-Path -LiteralPath {_ps_quote(str(reply_output_file))}) {{",
            f"    $replyText = [string][System.IO.File]::ReadAllText({_ps_quote(str(reply_output_file))}, [System.Text.Encoding]::UTF8)",
            "}",
            "$resultPayload = @{",
            f"    launch_id = {_ps_quote(launch_id)}",
            f"    handoff_id = {_ps_quote(handoff_id)}",
            f"    thread_id = {_ps_quote(thread_id)}",
            f"    agent = {_ps_quote(agent)}",
            f"    mode = {_ps_quote(mode)}",
            f"    workspace_path = {_ps_quote(str(workspace_path))}",
            f"    resume_session_id = {_ps_quote(resume_session_id)}",
            f"    audit_prompt_sha256 = {_ps_quote(audit_prompt_sha256)}",
            f"    auto_reply_on_exit = ${str(bool(auto_reply_on_exit)).lower()}",
            "    started_epoch = [int64]$startedEpoch",
            "    exit_code = [int]$exitCode",
            "    reply_text = [string]$replyText",
            "}",
            "$resultJson = $resultPayload | ConvertTo-Json -Depth 3 -Compress",
            f"[System.IO.File]::WriteAllText({_ps_quote(str(result_file))}, $resultJson, [System.Text.UTF8Encoding]::new($false))",
            callback_block,
            "Write-Host ''",
            "Write-Host '[shared-context] 会话已结束并保留在本机聊天历史中。' -ForegroundColor Cyan",
        ]
    )


class VisibleAgentLauncher:
    """Launch visible, history-persisted local agent CLI sessions with full audit."""

    def __init__(self, paths: ContextPaths):
        self.paths = paths
        self.store = CollaborationLocalStore(paths)
        self.audit = AuditLog(paths)

    def launch(
        self,
        *,
        actor_user_id: str,
        agent: str,
        workspace_path: Path,
        prompt_text: str,
        handoff_id: str,
        thread_id: str = "",
        mode: str = "interactive",
        resume_session_id: str = "",
        image_paths: list[str] | None = None,
        auto_reply_on_exit: bool = False,
        sidecar_callback_url: str = "",
        sidecar_token: str = "",
        window_title: str = "",
        permission_mode: str = "default",
        add_dirs: list[str] | None = None,
        extra_env: Mapping[str, str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        validate_collaboration_prompt_attribution(prompt_text)
        ws = workspace_path.expanduser().resolve()
        if not ws.is_dir():
            return {"status": "invalid_request", "reason": "workspace_directory_not_found"}
        clean_agent = str(agent or "codex").strip().casefold()
        clean_mode = str(mode or "interactive").strip().casefold()
        clean_perm = normalize_cli_permission_mode(permission_mode, default="default")
        effective_thread = str(thread_id or handoff_id).strip()
        archive = self.store.archive_prompt(prompt_text, label=f"{clean_agent}-{clean_mode}")
        launch_id = f"launch-{uuid4().hex[:12]}"
        reply_output_file = self.store.launches_dir / f"{launch_id}.reply.md"

        # Always copy to clipboard as an immediate convenience? Only when requested or
        # when falling back to GUI app, so we don't clobber clipboard unnecessarily on CLI launch.
        try:
            argv = build_agent_cli_argv(
                agent=clean_agent,
                workspace_path=ws,
                prompt_text=prompt_text,
                mode=clean_mode,
                resume_session_id=resume_session_id,
                image_paths=image_paths,
                reply_output_path=reply_output_file if clean_mode == "quick_query" else None,
                permission_mode=clean_perm,
                add_dirs=add_dirs,
                home=self.paths.root,
            )
        except FileNotFoundError as exc:
            # Graceful fallback for Antigravity Desktop App (or missing CLI):
            copied = copy_text_to_clipboard(prompt_text)
            app_launched = False
            app_path = ""
            if clean_agent == "antigravity":
                app_path = antigravity_desktop_executable()
                if app_path and not dry_run:
                    try:
                        subprocess.Popen(
                            [app_path, str(ws)],
                            cwd=str(ws),
                            env=build_collaboration_child_env(),
                        )
                        app_launched = True
                    except OSError:
                        app_launched = False
            self.audit.record(
                "collaboration_agent_launch",
                actor_user_id=actor_user_id,
                action="launch_fallback",
                decision="allow",
                reason=str(exc),
                resource_id=handoff_id,
                payload={
                    "agent": clean_agent,
                    "mode": clean_mode,
                    "thread_id": effective_thread,
                    "workspace_path": str(ws),
                    "clipboard_copied": copied,
                    "app_launched": app_launched,
                    "app_path": app_path,
                    **archive,
                },
            )
            return {
                "status": "fallback_clipboard",
                "reason": str(exc),
                "agent": clean_agent,
                "mode": clean_mode,
                "handoff_id": handoff_id,
                "thread_id": effective_thread,
                "workspace_path": str(ws),
                "clipboard_copied": copied,
                "app_launched": app_launched,
                **archive,
            }

        self.store.launches_dir.mkdir(parents=True, exist_ok=True)
        prompt_file = self.store.launches_dir / f"{launch_id}.prompt.txt"
        result_file = self.store.launches_dir / f"{launch_id}.result.json"
        runner_file = self.store.launches_dir / f"{launch_id}.ps1"
        prompt_file.write_text(prompt_text, encoding="utf-8")

        executable = argv[0]
        if os.name == "nt":
            script_text = _build_windows_runner_script(
                launch_id=launch_id,
                agent=clean_agent,
                argv=argv,
                mode=clean_mode,
                workspace_path=ws,
                prompt_file=prompt_file,
                reply_output_file=reply_output_file,
                result_file=result_file,
                handoff_id=handoff_id,
                thread_id=effective_thread,
                resume_session_id=resume_session_id,
                auto_reply_on_exit=auto_reply_on_exit,
                sidecar_callback_url=sidecar_callback_url,
                sidecar_token=sidecar_token,
                audit_prompt_sha256=archive["prompt_sha256"],
                permission_mode=clean_perm,
                extra_env=extra_env,
            )
            # UTF-8 with BOM so Windows PowerShell 5.1 always decodes Chinese text accurately.
            runner_file.write_text(script_text, encoding="utf-8-sig")
            wt_bin = shutil.which("wt.exe") or shutil.which("wt")
            ps_bin = str(
                Path(os.environ.get("SystemRoot", r"C:\Windows"))
                / "System32"
                / "WindowsPowerShell"
                / "v1.0"
                / "powershell.exe"
            )
            title = (window_title or f"shared-context | {clean_agent} | {handoff_id[:20]}").replace('"', "'")
            if wt_bin:
                launch_cmd = [
                    wt_bin,
                    "-w",
                    "new",
                    "-d",
                    str(ws),
                    "--title",
                    title,
                    ps_bin,
                    "-NoLogo",
                    "-NoExit",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(runner_file),
                ]
            else:
                launch_cmd = [
                    ps_bin,
                    "-NoLogo",
                    "-NoExit",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(runner_file),
                ]
        else:
            launch_cmd = argv

        pid = 0
        if not dry_run:
            env = build_collaboration_child_env()
            if extra_env:
                for ek, ev in extra_env.items():
                    env[str(ek)] = str(ev)
            popen_kwargs: dict[str, Any] = {"cwd": str(ws), "env": env}
            if os.name == "nt":
                # Explicitly visible console; NEVER CREATE_NO_WINDOW.
                if not launch_cmd[0].casefold().endswith("wt.exe"):
                    popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            proc = subprocess.Popen(launch_cmd, **popen_kwargs)
            pid = int(proc.pid or 0)

        self.audit.record(
            "collaboration_agent_launch",
            actor_user_id=actor_user_id,
            action="launch_visible_cli",
            decision="allow",
            reason=f"{clean_agent}:{clean_mode}:history_persisted",
            resource_id=handoff_id,
            payload={
                "launch_id": launch_id,
                "agent": clean_agent,
                "mode": clean_mode,
                "permission_mode": clean_perm,
                "thread_id": effective_thread,
                "resume_session_id": resume_session_id,
                "workspace_path": str(ws),
                "executable": executable,
                "auto_reply_on_exit": bool(auto_reply_on_exit),
                "history_persisted": True,
                "visible_terminal": True,
                "pid": pid,
                "dry_run": bool(dry_run),
                "runner_script": str(runner_file) if os.name == "nt" else "",
                **archive,
            },
        )
        return {
            "status": "ok",
            "launch_id": launch_id,
            "agent": clean_agent,
            "mode": clean_mode,
            "permission_mode": clean_perm,
            "handoff_id": handoff_id,
            "thread_id": effective_thread,
            "resume_session_id": resume_session_id,
            "workspace_path": str(ws),
            "launch_command": launch_cmd,
            "cli_argv_preview": argv[:-1] + ["<attributed_prompt>"],
            "history_persisted": True,
            "visible_terminal": True,
            "pid": pid,
            "auto_reply_on_exit": bool(auto_reply_on_exit),
            "reply_output_file": str(reply_output_file),
            "result_file": str(result_file),
            **archive,
        }
