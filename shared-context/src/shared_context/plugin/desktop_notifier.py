from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from ..contracts.http_client import get_json, post_json
from ..contracts.paths import ContextPaths, default_home
from ..contracts.storage import ProcessFileLock
from ..contracts.work_intent import build_inbound_collaboration_prompt
from ..runtime_launch import agent_command
from .agent_launcher import copy_text_to_clipboard


DESKTOP_POPUP_ENV = "SHARED_CONTEXT_DESKTOP_POPUP"
WORKBENCH_EXE_ENV = "SHARED_CONTEXT_WORKBENCH_EXE"


def find_workbench_executable() -> Path | None:
    """Locate shared-context-workbench.exe across env override, sibling distribution, dev dist, and LocalAppData."""
    candidates: list[Path] = []
    env_override = str(os.environ.get(WORKBENCH_EXE_ENV, "")).strip()
    if env_override:
        candidates.append(Path(env_override))
    exe_path = Path(sys.executable).resolve()
    # Frozen sidecar inside <runtime>/shared-context-client/shared-context-client.exe -> sibling shared-context-workbench/
    for base in (exe_path.parent, exe_path.parent.parent):
        candidates.append(base / "shared-context-workbench" / "shared-context-workbench.exe")
        candidates.append(base / "shared-context-workbench.exe")
    # Dev source tree: <repo>/shared-context/src/shared_context/plugin/desktop_notifier.py -> <repo>/shared-context/dist/
    repo_dist = Path(__file__).resolve().parents[3] / "dist" / "shared-context-workbench" / "shared-context-workbench.exe"
    candidates.append(repo_dist)
    # Unity McpServices extracted runtime in LocalAppData
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(Path(local_app) / "qz-mcp" / "runtime" / "shared-context-workbench" / "shared-context-workbench.exe")
        candidates.append(Path(local_app) / "shared-context" / "workbench" / "shared-context-workbench.exe")
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def open_notification_in_workbench(notif: dict[str, Any]) -> bool:
    """Launch or focus Shared Context Workbench directly on the target module & item."""
    exe = find_workbench_executable()
    if exe is None:
        return False
    event_type = str(notif.get("event_type") or "work_intent_handoff").strip()
    if event_type in {"conflict_review_request", "conflict_review_result"}:
        module_id = "changes"
        selected_id = str(notif.get("review_id") or "").strip()
    else:
        module_id = "inbox"
        selected_id = str(notif.get("handoff_id") or "").strip()
    cmd = [str(exe), "--module", module_id]
    if selected_id:
        cmd.extend(["--selected", selected_id])
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    try:
        subprocess.Popen(cmd, **popen_kwargs)
        return True
    except OSError:
        return False


def desktop_popup_enabled() -> bool:
    raw = str(os.environ.get(DESKTOP_POPUP_ENV, "1")).strip().lower()
    if raw in {"0", "false", "off", "no", "disabled"}:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return os.name == "nt"


def _sidecar_connection(paths: ContextPaths, *, sidecar_port: int = 0) -> tuple[str, str]:
    services = paths.runtime / "services"
    auth = json.loads((services / "sidecar-auth" / "auth.json").read_text(encoding="utf-8"))
    token = str(auth["token"])
    if 1 <= sidecar_port <= 65535:
        return f"http://127.0.0.1:{sidecar_port}", token
    record = json.loads((services / "sidecar.json").read_text(encoding="utf-8"))
    port = int(record["port"])
    return f"http://127.0.0.1:{port}", token


def spawn_desktop_popup(
    home: Path,
    *,
    team_home: Path | None = None,
    sidecar_port: int = 0,
    force: bool = False,
) -> bool:
    """Spawn the single-instance Windows notification card process if enabled."""

    if not force and not desktop_popup_enabled():
        return False
    paths = ContextPaths(home, team_home)
    lock_path = paths.runtime / "collaboration" / "popup.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    probe = ProcessFileLock(lock_path)
    try:
        probe.acquire(timeout=0.0)
    except TimeoutError:
        return True
    else:
        probe.release()

    cmd = [
        *agent_command("shared_context.plugin.desktop_notifier"),
        "--home",
        str(paths.root),
    ]
    if os.name == "nt" and cmd and Path(cmd[0]).name.casefold() == "python.exe":
        pyw = Path(cmd[0]).with_name("pythonw.exe")
        if pyw.is_file():
            cmd[0] = str(pyw)
    if team_home is not None:
        cmd.extend(["--team-home", str(team_home)])
    if 1 <= sidecar_port <= 65535:
        cmd.extend(["--sidecar-port", str(sidecar_port)])
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    try:
        subprocess.Popen(cmd, **popen_kwargs)
        return True
    except OSError:
        return False


def _enable_windows_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _apply_windows_card_style(hwnd: int) -> None:
    if os.name != "nt" or not hwnd:
        return
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2
        pref = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            33,
            ctypes.byref(pref),
            ctypes.sizeof(pref),
        )
        # DWMWA_BORDER_COLOR = 34 (COLORREF 0x00634536 subtle dark slate Win11 border)
        border = ctypes.c_uint(0x00634536)
        dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            34,
            ctypes.byref(border),
            ctypes.sizeof(border),
        )
    except Exception:
        pass


def _windows_work_area() -> tuple[int, int, int, int]:
    if os.name == "nt":
        try:
            class RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            rect = RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        except Exception:
            pass
    return 0, 0, 1920, 1040


def _is_reading_card(notif: dict[str, Any]) -> bool:
    event_type = str(notif.get("event_type") or "work_intent_handoff")
    collab_mode = str(notif.get("collaboration_mode") or "handoff")
    exec_mode = str(notif.get("execution_mode") or "")
    if event_type == "conflict_review_result":
        return True
    if event_type == "work_intent_handoff" and collab_mode == "notify":
        return True
    if event_type == "work_intent_reply" and (collab_mode == "notify" or exec_mode == "human_message"):
        return True
    return False


def _card_tag(item: dict[str, Any]) -> tuple[str, str, str]:
    notif = item.get("notification") or {}
    event_type = str(notif.get("event_type") or "")
    if event_type == "conflict_review_request":
        return "冲突预审", "#FEF3C7", "#B45309"
    if event_type == "conflict_review_result":
        return "预审回执", "#E8F8EE", "#15803D"
    if event_type == "work_intent_reply":
        if _is_reading_card(notif):
            return "回复", "#E8F8EE", "#15803D"
        return "回传", "#E8F8EE", "#15803D"
    if event_type == "reply_preview":
        return "确认回传", "#FEF3C7", "#B45309"
    mode = str(notif.get("collaboration_mode") or "handoff")
    intent_type = str(notif.get("intent_type") or "general_intent")
    if mode == "notify":
        return "消息", "#E6F7F5", "#0F766E"
    if mode == "quick_query":
        return "快查", "#E8F1FF", "#1D4ED8"
    if mode == "collaborate":
        return "协作", "#F1ECFF", "#6D28D9"
    labels = {
        "bug_diagnosis": ("Bug", "#FEECEB", "#B91C1C"),
        "experience_optimization": ("优化", "#FFF1E6", "#C2410C"),
        "new_feature_design": ("新功能", "#E6F4FF", "#0369A1"),
        "feasibility_validation": ("验证", "#F3ECFF", "#7E22CE"),
        "general_intent": ("协作", "#EEF2FF", "#4338CA"),
    }
    return labels.get(intent_type, ("协作", "#EEF2FF", "#4338CA"))


def _draw_rounded_rect(
    canvas: Any,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    r: int,
    **kwargs: Any,
) -> int:
    points = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, splinesteps=24, **kwargs)


class _PillButton:
    """Crisp, rounded flat button with hover feedback and DPI-safe auto width."""

    def __init__(
        self,
        parent: Any,
        *,
        tk: Any,
        text: str,
        command: Callable[[], None],
        bg_parent: str,
        fill: str,
        hover_fill: str,
        fg: str,
        outline: str = "",
        width: int = 76,
        height: int = 29,
        radius: int = 8,
        font: tuple[Any, ...] = ("Microsoft YaHei UI", 9),
        min_pad_x: int = 22,
    ):
        self.tk = tk
        self.command = command
        self.fill = fill
        self.hover_fill = hover_fill
        self.fg = fg
        self.outline = outline
        self.min_pad_x = min_pad_x
        self.height = height
        self.radius = radius
        self.font = font
        self.text = text
        self.enabled = True
        self.width = self._fit_width(text, width)
        self.canvas = tk.Canvas(
            parent,
            width=self.width,
            height=height,
            bg=bg_parent,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._hovered = False
        self._redraw()
        self.canvas.bind("<Enter>", self._on_enter)
        self.canvas.bind("<Leave>", self._on_leave)
        self.canvas.bind("<ButtonRelease-1>", self._on_click)

    def _fit_width(self, text: str, requested: int) -> int:
        try:
            from tkinter import font as tkfont

            measured = int(tkfont.Font(font=self.font).measure(text)) + self.min_pad_x
            return max(int(requested), measured)
        except Exception:
            return int(requested)

    def pack(self, **kwargs: Any) -> None:
        self.canvas.pack(**kwargs)

    def set_text(self, text: str, *, width: int | None = None) -> None:
        self.text = text
        target = self.width if width is None else width
        self.width = self._fit_width(text, target)
        self.canvas.configure(width=self.width)
        self._redraw()

    def set_style(
        self,
        *,
        fill: str | None = None,
        hover_fill: str | None = None,
        fg: str | None = None,
        outline: str | None = None,
    ) -> None:
        if fill is not None:
            self.fill = fill
        if hover_fill is not None:
            self.hover_fill = hover_fill
        if fg is not None:
            self.fg = fg
        if outline is not None:
            self.outline = outline
        self._redraw()

    def _redraw(self) -> None:
        self.canvas.delete("all")
        bg = self.hover_fill if (self._hovered and self.enabled) else self.fill
        _draw_rounded_rect(
            self.canvas,
            1,
            1,
            self.width - 1,
            self.height - 1,
            self.radius,
            fill=bg,
            outline=self.outline or bg,
            width=1,
        )
        self.canvas.create_text(
            self.width // 2,
            self.height // 2,
            text=self.text,
            fill=self.fg,
            font=self.font,
        )

    def _on_enter(self, _event: Any) -> None:
        self._hovered = True
        self._redraw()

    def _on_leave(self, _event: Any) -> None:
        self._hovered = False
        self._redraw()

    def _on_click(self, _event: Any) -> None:
        if self.enabled:
            self.command()


def run_popup_app(
    home: Path,
    *,
    team_home: Path | None = None,
    sidecar_port: int = 0,
    preview_items: list[dict[str, Any]] | None = None,
    auto_close_ms: int = 0,
) -> int:
    """Render a compact, modern Windows 11 floating notification card."""

    import tkinter as tk

    _enable_windows_dpi_awareness()
    paths = ContextPaths(home, team_home)
    lock: ProcessFileLock | None = None
    if preview_items is None:
        lock_path = paths.runtime / "collaboration" / "popup.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = ProcessFileLock(lock_path)
        try:
            lock.acquire(timeout=0.0)
        except TimeoutError:
            return 0

    try:
        return _run_tk_loop(
            tk=tk,
            paths=paths,
            sidecar_port=sidecar_port,
            preview_items=preview_items,
            auto_close_ms=auto_close_ms,
        )
    finally:
        if lock is not None:
            lock.release()


def _run_tk_loop(
    *,
    tk: Any,
    paths: ContextPaths,
    sidecar_port: int = 0,
    preview_items: list[dict[str, Any]] | None,
    auto_close_ms: int,
) -> int:
    card_bg = "#10141D"
    surface_bg = "#151B26"
    track_bg = "#1C2332"
    border_col = "#364563"
    text_primary = "#F1F5F9"
    text_secondary = "#C2CDE0"
    text_muted = "#8B9BB5"
    accent_fill = "#6366F1"
    accent_hover = "#818CF8"

    state: dict[str, Any] = {
        "cards": [],
        "index": 0,
        "agents": [
            {"agent": "codex", "label": "Codex", "cli_available": True},
            {"agent": "antigravity", "label": "Antigravity", "cli_available": False},
        ],
        "selected_agent": "codex",
        "workspaces": [],
        "selected_workspace": "",
        "remote_interaction_enabled": False,
        "card_width": 390,
        "reading_mode": False,
        "ai_drawer_open": False,
        "reply_placeholder": "",
        "reply_has_placeholder": True,
        "dismissed_keys": set(),
        "drag_x": 0,
        "drag_y": 0,
    }

    def fetch_pending() -> dict[str, Any]:
        if preview_items is not None:
            return {
                "status": "ok",
                "items": list(preview_items),
                "agents": state["agents"],
                "workspaces": [
                    {
                        "workspace_id": "shared-context",
                        "display_name": "shared-context",
                        "root_path": str(Path.cwd()),
                    }
                ],
                "remote_agent_interaction_enabled": True,
                "collaboration_cli_permission_mode": "full_access",
            }
        try:
            base_url, token = _sidecar_connection(paths, sidecar_port=sidecar_port)
            return get_json(f"{base_url}/collaboration/pending", token=token, timeout=2.0)
        except Exception:
            return {"status": "error", "items": []}

    def post_action(payload: dict[str, Any]) -> dict[str, Any]:
        if preview_items is not None:
            action = payload.get("action")
            if action == "copy":
                item = current_card() or {}
                notif = item.get("notification") or {}
                if _is_reading_card(notif) and not payload.get("as_ai_prompt"):
                    title = str(notif.get("title") or notif.get("handoff_title") or "").strip()
                    body = str(
                        notif.get("body_text")
                        or notif.get("details")
                        or notif.get("summary")
                        or notif.get("goal")
                        or ""
                    ).strip()
                    plain = f"{title}\n\n{body}".strip() if title and body and not body.startswith(title) else (title or body)
                    copy_text_to_clipboard(plain)
                else:
                    sample_prompt = build_inbound_collaboration_prompt(
                        handoff_id=str(notif.get("handoff_id") or "preview-1"),
                        sender_user_id=str(notif.get("sender_user_id") or "gz10001"),
                        sender_display_name=str(notif.get("sender_display_name") or "张三"),
                        workspace_label=state["selected_workspace"],
                        collaboration_mode=str(notif.get("collaboration_mode") or "collaborate"),
                        intent={
                            "intent_type": notif.get("intent_type") or "general_intent",
                            "title": notif.get("title") or "",
                            "goal": notif.get("goal") or "",
                        },
                        expect_reply=bool(payload.get("auto_reply", False)),
                    )
                    copy_text_to_clipboard(sample_prompt)
            return {"status": "ok", "preview": True, "action": action}
        try:
            base_url, token = _sidecar_connection(paths, sidecar_port=sidecar_port)
            return post_json(
                f"{base_url}/collaboration/action",
                payload,
                token=token,
                timeout=8.0,
            )
        except Exception as exc:
            return {"status": "error", "reason": str(exc)}

    initial = fetch_pending()
    cards = list(initial.get("items") or [])
    if not cards:
        return 0
    state["cards"] = cards
    if initial.get("agents"):
        # Keep popup clean: show Codex & Antigravity plus any installed CLI (Claude Code / CodeMaker)
        filtered = [
            a for a in initial["agents"]
            if a.get("agent") in {"codex", "antigravity"} or a.get("cli_available")
        ]
        state["agents"] = filtered[:4] or list(initial["agents"])[:2]
    if initial.get("workspaces"):
        state["workspaces"] = list(initial["workspaces"])
    state["remote_interaction_enabled"] = bool(initial.get("remote_agent_interaction_enabled", False))
    state["cli_permission_mode"] = str(initial.get("collaboration_cli_permission_mode") or "full_access")
    state["perm_mode_dirty"] = False
    for a in state["agents"]:
        if a.get("cli_available"):
            state["selected_agent"] = str(a.get("agent") or "codex")
            break

    root = tk.Tk()
    root.title("shared-context")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=border_col)

    try:
        dpi_scale = max(1.0, min(2.5, float(root.winfo_fpixels("1i")) / 96.0))
    except Exception:
        dpi_scale = 1.0

    def s(px: int) -> int:
        return max(1, int(round(px * dpi_scale)))

    compact_width = s(420)
    reading_width = s(520)
    state["card_width"] = compact_width
    font_sender = ("Microsoft YaHei UI", 9, "bold")
    font_tag = ("Microsoft YaHei UI", 8)
    font_title = ("Microsoft YaHei UI", 10, "bold")
    font_title_lg = ("Microsoft YaHei UI", 11, "bold")
    font_body = ("Microsoft YaHei UI", 9)
    font_reading = ("Microsoft YaHei UI", 9)
    font_small = ("Microsoft YaHei UI", 8)
    font_btn = ("Microsoft YaHei UI", 9, "bold")

    # Configure sleek thin scrollbar style when ttk is available
    use_ttk_scroll = False
    try:
        from tkinter import ttk

        style = ttk.Style(root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(
            "SC.Vertical.TScrollbar",
            gripcount=0,
            background="#CBD5E1",
            darkcolor="#CBD5E1",
            lightcolor="#CBD5E1",
            troughcolor=surface_bg,
            bordercolor=surface_bg,
            arrowsize=0,
            width=8,
        )
        style.map(
            "SC.Vertical.TScrollbar",
            background=[("active", "#94A3B8"), ("pressed", "#64748B")],
        )
        use_ttk_scroll = True
    except Exception:
        ttk = None  # type: ignore[assignment]

    outer = tk.Frame(root, bg=card_bg, bd=0, highlightthickness=0)
    outer.pack(fill="both", expand=True, padx=1, pady=1)

    # --- Top bar (compact, draggable, Fig. 1 inspired) ---
    header = tk.Frame(outer, bg=card_bg, padx=14, pady=10)
    header.pack(fill="x")

    def start_drag(event: Any) -> None:
        state["drag_x"] = event.x
        state["drag_y"] = event.y

    def do_drag(event: Any) -> None:
        x = root.winfo_x() + event.x - state["drag_x"]
        y = root.winfo_y() + event.y - state["drag_y"]
        root.geometry(f"+{x}+{y}")

    def bind_drag(widget: Any) -> None:
        widget.bind("<ButtonPress-1>", start_drag)
        widget.bind("<B1-Motion>", do_drag)

    bind_drag(header)

    # Tiny vector brand mark
    mark = tk.Canvas(header, width=16, height=16, bg=card_bg, highlightthickness=0, bd=0)
    mark.create_oval(2, 2, 14, 14, outline="#6366F1", width=1.8)
    mark.create_oval(6, 6, 10, 10, fill="#6366F1", outline="")
    mark.pack(side="left", padx=(0, 7))
    bind_drag(mark)

    sender_lbl = tk.Label(header, text="", bg=card_bg, fg=text_primary, font=font_sender)
    sender_lbl.pack(side="left")
    bind_drag(sender_lbl)

    tag_lbl = tk.Label(header, text="", bg="#EEF2FF", fg="#4338CA", font=font_tag, padx=6, pady=1)
    tag_lbl.pack(side="left", padx=(7, 0))
    bind_drag(tag_lbl)

    close_lbl = tk.Label(
        header,
        text="✕",
        bg=card_bg,
        fg=text_muted,
        font=("Segoe UI", 9),
        padx=5,
        pady=1,
        cursor="hand2",
    )
    close_lbl.pack(side="right")
    close_lbl.bind("<Enter>", lambda _e: close_lbl.configure(fg=text_primary, bg="#222B3D"))
    close_lbl.bind("<Leave>", lambda _e: close_lbl.configure(fg=text_muted, bg=card_bg))
    close_lbl.bind("<ButtonRelease-1>", lambda _e: on_dismiss_current())

    # Prominent high-contrast queue pager pill (only packed when >1 card)
    pager_bg = "#1C2332"
    pager_hover_bg = "#252F44"
    pager_frame = tk.Frame(
        header,
        bg=pager_bg,
        highlightthickness=1,
        highlightbackground="#4F46E5",
        padx=s(2),
        pady=s(1),
    )
    prev_lbl = tk.Label(
        pager_frame,
        text="‹",
        bg=pager_bg,
        fg="#A5B4FC",
        font=("Segoe UI", 10, "bold"),
        padx=s(5),
        pady=0,
        cursor="hand2",
    )
    count_lbl = tk.Label(
        pager_frame,
        text="",
        bg=pager_bg,
        fg="#E2E8F0",
        font=("Microsoft YaHei UI", 9, "bold"),
        padx=s(3),
        pady=0,
    )
    next_lbl = tk.Label(
        pager_frame,
        text="›",
        bg=pager_bg,
        fg="#A5B4FC",
        font=("Segoe UI", 10, "bold"),
        padx=s(5),
        pady=0,
        cursor="hand2",
    )
    prev_lbl.bind("<Enter>", lambda _e: prev_lbl.configure(bg=pager_hover_bg))
    prev_lbl.bind("<Leave>", lambda _e: prev_lbl.configure(bg=pager_bg))
    next_lbl.bind("<Enter>", lambda _e: next_lbl.configure(bg=pager_hover_bg))
    next_lbl.bind("<Leave>", lambda _e: next_lbl.configure(bg=pager_bg))
    prev_lbl.pack(side="left")
    count_lbl.pack(side="left")
    next_lbl.pack(side="left")

    # Subtle workspace chip (clickable menu if multiple workspaces)
    ws_chip = tk.Label(header, text="", bg=card_bg, fg=text_muted, font=font_small, padx=4, cursor="hand2")
    ws_chip.pack(side="right", padx=(0, 6))

    ws_menu = tk.Menu(root, tearoff=0, font=font_small)

    def show_ws_menu(event: Any) -> None:
        if len(state["workspaces"]) <= 1:
            return
        ws_menu.delete(0, "end")
        for ws in state["workspaces"]:
            ws_path = str(ws.get("root_path") or "")
            ws_name = str(ws.get("display_name") or Path(ws_path).name)
            ws_menu.add_command(
                label=f"{ws_name}  ({ws_path})",
                command=lambda p=ws_path, n=ws_name: _select_workspace(p, n),
            )
        ws_menu.tk_popup(event.x_root, event.y_root)

    def _select_workspace(path: str, name: str) -> None:
        state["selected_workspace"] = path
        suffix = " ▾" if len(state["workspaces"]) > 1 else ""
        ws_chip.configure(text=f"{name}{suffix}")

    ws_chip.bind("<ButtonRelease-1>", show_ws_menu)

    # --- Content area (compact frameless OR large scrollable reading box) ---
    content = tk.Frame(outer, bg=card_bg, padx=16, pady=0)
    content.pack(fill="both", expand=True)

    title_lbl = tk.Label(
        content,
        text="",
        bg=card_bg,
        fg=text_primary,
        font=font_title,
        anchor="w",
        justify="left",
        wraplength=compact_width - 34,
        cursor="hand2",
    )
    title_lbl.pack(fill="x", pady=(0, 4))

    subtitle_lbl = tk.Label(
        content,
        text="",
        bg=card_bg,
        fg=text_muted,
        font=font_small,
        anchor="w",
        justify="left",
        wraplength=reading_width - 36,
    )

    body_lbl = tk.Label(
        content,
        text="",
        bg=card_bg,
        fg=text_secondary,
        font=font_body,
        anchor="w",
        justify="left",
        wraplength=compact_width - 34,
        cursor="hand2",
    )
    body_lbl.pack(fill="x", pady=(0, 8))

    # Scrollable read-only reading box shown ONLY for large human-readable cards
    reading_border = tk.Frame(content, bg=border_col, padx=1, pady=1)
    reading_inner = tk.Frame(reading_border, bg=surface_bg)
    reading_inner.pack(fill="both", expand=True)
    reading_text = tk.Text(
        reading_inner,
        height=9,
        wrap="word",
        bg=surface_bg,
        fg=text_primary,
        font=font_reading,
        bd=0,
        highlightthickness=0,
        padx=12,
        pady=10,
        spacing1=2,
        spacing2=3,
        spacing3=4,
        selectbackground="#312E81",
        selectforeground="#F8FAFC",
        cursor="xterm",
    )
    if use_ttk_scroll and ttk is not None:
        reading_scroll = ttk.Scrollbar(
            reading_inner,
            orient="vertical",
            command=reading_text.yview,
            style="SC.Vertical.TScrollbar",
        )
    else:
        reading_scroll = tk.Scrollbar(
            reading_inner,
            orient="vertical",
            command=reading_text.yview,
            width=10,
            bd=0,
        )
    reading_text.configure(yscrollcommand=reading_scroll.set)
    reading_text.pack(side="left", fill="both", expand=True)
    reading_scroll.pack(side="right", fill="y", padx=(0, 2), pady=4)

    def _reading_key_guard(event: Any) -> str | None:
        # Allow copy/select-all and navigation keys; block all text mutation.
        ctrl = bool(event.state & 0x4)
        keysym = str(getattr(event, "keysym", "") or "")
        if ctrl and keysym.lower() in {"c", "a"}:
            return None
        if keysym in {"Up", "Down", "Left", "Right", "Prior", "Next", "Home", "End", "Shift_L", "Shift_R", "Control_L", "Control_R"}:
            return None
        return "break"

    def _reading_wheel(event: Any) -> str:
        delta = int(getattr(event, "delta", 0) or 0)
        if delta:
            reading_text.yview_scroll(int(-1 * (delta / 120)), "units")
        return "break"

    reading_text.bind("<Key>", _reading_key_guard)
    reading_text.bind("<MouseWheel>", _reading_wheel)

    # Inline quick-reply bar (Fig. 1 inspired) shown ONLY for large reading cards
    quick_reply_wrap = tk.Frame(content, bg=border_col, padx=1, pady=1)
    quick_reply_inner = tk.Frame(quick_reply_wrap, bg=surface_bg, padx=10, pady=5)
    quick_reply_inner.pack(fill="both", expand=True)
    quick_reply_entry = tk.Entry(
        quick_reply_inner,
        bg=surface_bg,
        fg=text_muted,
        insertbackground=text_primary,
        font=font_body,
        bd=0,
        highlightthickness=0,
    )
    quick_reply_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))

    def _get_quick_reply_text() -> str:
        if state["reply_has_placeholder"]:
            return ""
        return quick_reply_entry.get().strip()

    def _sync_quick_reply_button(*_args: Any) -> None:
        has_text = bool(_get_quick_reply_text())
        if has_text:
            quick_reply_send_btn.set_style(
                fill=accent_fill,
                hover_fill=accent_hover,
                fg="#FFFFFF",
                outline=accent_fill,
            )
        else:
            quick_reply_send_btn.set_style(
                fill=track_bg,
                hover_fill="#252F44",
                fg=text_muted,
                outline=border_col,
            )

    def _reset_quick_reply_input(placeholder: str) -> None:
        state["reply_placeholder"] = placeholder
        state["reply_has_placeholder"] = True
        quick_reply_entry.delete(0, "end")
        quick_reply_entry.insert(0, placeholder)
        quick_reply_entry.configure(fg=text_muted)
        quick_reply_wrap.configure(bg=border_col)
        _sync_quick_reply_button()

    def _on_reply_focus_in(_event: Any) -> None:
        quick_reply_wrap.configure(bg=accent_fill)
        if state["reply_has_placeholder"]:
            state["reply_has_placeholder"] = False
            quick_reply_entry.delete(0, "end")
            quick_reply_entry.configure(fg=text_primary)
        _sync_quick_reply_button()

    def _on_reply_focus_out(_event: Any) -> None:
        quick_reply_wrap.configure(bg=border_col)
        if not quick_reply_entry.get().strip():
            _reset_quick_reply_input(state["reply_placeholder"])
        else:
            _sync_quick_reply_button()

    quick_reply_entry.bind("<FocusIn>", _on_reply_focus_in)
    quick_reply_entry.bind("<FocusOut>", _on_reply_focus_out)
    quick_reply_entry.bind("<KeyRelease>", _sync_quick_reply_button)

    def on_quick_reply(_event: Any = None) -> None:
        item = current_card()
        if item is None:
            return
        text = _get_quick_reply_text()
        if not text:
            quick_reply_entry.focus_set()
            return
        notif = item.get("notification") or {}
        if str(notif.get("event_type") or "") == "conflict_review_request":
            res = post_action(
                {
                    "action": "conflict_respond",
                    "event_key": item.get("event_key", ""),
                    "review_id": notif.get("review_id", ""),
                    "response_mode": "declined",
                    "note": text,
                }
            )
            if res.get("status") == "ok":
                ek = str(item.get("event_key") or "").strip()
                if ek:
                    state["dismissed_keys"].add(ek)
                set_notice("已告知对方暂不共享", "#15803D")
                root.after(700, lambda k=ek: remove_card_by_key(k))
            else:
                set_notice(f"回复失败：{res.get('reason', 'error')}", "#DC2626")
            return
        res = post_action(
            {
                "action": "quick_reply",
                "event_key": item.get("event_key", ""),
                "handoff_id": notif.get("handoff_id", ""),
                "text": text,
            }
        )
        if res.get("status") == "ok":
            if res.get("preview"):
                _reset_quick_reply_input(state["reply_placeholder"])
                set_notice(f"预览模式：已发送快捷回复「{text[:24]}」", "#15803D")
            else:
                ek = str(item.get("event_key") or "").strip()
                if ek:
                    state["dismissed_keys"].add(ek)
                set_notice("已发送回复", "#15803D")
                root.after(700, lambda k=ek: remove_card_by_key(k))
        else:
            set_notice(f"回复失败：{res.get('reason', 'error')}", "#DC2626")

    quick_reply_entry.bind("<Return>", on_quick_reply)
    quick_reply_send_btn = _PillButton(
        quick_reply_inner,
        tk=tk,
        text="回复",
        command=on_quick_reply,
        bg_parent=surface_bg,
        fill=track_bg,
        hover_fill="#252F44",
        fg=text_muted,
        outline=border_col,
        width=s(52),
        height=s(24),
        radius=s(6),
        font=font_small,
        min_pad_x=s(20),
    )
    quick_reply_send_btn.pack(side="right")

    # Subtle expandable AI drawer (ONLY for large reading cards when user clicks 转给 AI)
    ai_drawer = tk.Frame(content, bg=surface_bg, padx=s(10), pady=s(7))
    drawer_seg_frame = tk.Frame(ai_drawer, bg=track_bg, padx=2, pady=2)
    drawer_seg_frame.pack(side="left")

    # Editable box shown ONLY for reply_preview card
    edit_box = tk.Text(
        content,
        height=4,
        wrap="word",
        bg=surface_bg,
        fg=text_primary,
        font=font_body,
        bd=0,
        highlightthickness=1,
        highlightbackground=border_col,
        padx=8,
        pady=6,
    )

    # Single compact status/notice line (hidden when empty!)
    notice_lbl = tk.Label(
        content,
        text="",
        bg=card_bg,
        fg="#15803D",
        font=font_small,
        anchor="w",
        justify="left",
        wraplength=compact_width - s(36),
    )

    # --- Bottom control bar ---
    # Pack right_actions FIRST so Copy and Primary buttons can never be squeezed out
    # by left-side agent pills on high-DPI displays.
    footer = tk.Frame(outer, bg=card_bg, padx=s(14), pady=s(11))
    footer.pack(fill="x")

    right_actions = tk.Frame(footer, bg=card_bg)
    right_actions.pack(side="right", padx=(s(8), 0))

    # Left (compact mode): segmented agent selector pill
    seg_frame = tk.Frame(footer, bg=track_bg, padx=2, pady=2)
    seg_frame.pack(side="left")

    seg_buttons: list[tuple[str, Any, str]] = []

    def select_agent(agent_id: str) -> None:
        state["selected_agent"] = agent_id
        refresh_agent_pills()

    def refresh_agent_pills() -> None:
        for aid, lbl, inactive_bg in seg_buttons:
            active = aid == state["selected_agent"]
            lbl.configure(
                bg=surface_bg if active else inactive_bg,
                fg=text_primary if active else text_muted,
                font=("Microsoft YaHei UI", 8, "bold") if active else font_small,
            )

    def rebuild_agent_pills() -> None:
        for parent_frame in (seg_frame, drawer_seg_frame):
            for child in parent_frame.winfo_children():
                child.destroy()
        seg_buttons.clear()
        for parent_frame, inactive_bg in ((seg_frame, track_bg), (drawer_seg_frame, track_bg)):
            for entry in state["agents"]:
                aid = str(entry.get("agent") or "")
                label = str(entry.get("label") or aid)
                lbl = tk.Label(
                    parent_frame,
                    text=label,
                    bg=inactive_bg,
                    fg=text_muted,
                    font=font_small,
                    padx=s(7),
                    pady=s(3),
                    cursor="hand2",
                )
                lbl.pack(side="left")
                lbl.bind("<ButtonRelease-1>", lambda _e, a=aid: select_agent(a))
                seg_buttons.append((aid, lbl, inactive_bg))
        refresh_agent_pills()

    # Compact reply & full-access toggles right next to agent switcher
    auto_reply_var = tk.BooleanVar(value=False)
    full_access_var = tk.BooleanVar(value=(state["cli_permission_mode"] == "full_access"))

    def _on_toggle_full_access() -> None:
        state["cli_permission_mode"] = "full_access" if full_access_var.get() else "default"
        state["perm_mode_dirty"] = True

    def _cli_permission_payload() -> dict[str, Any]:
        return {
            "permission_mode": "full_access" if full_access_var.get() else "default",
            "save_permission_mode": bool(state.get("perm_mode_dirty", False)),
        }

    reply_chk = tk.Checkbutton(
        footer,
        text="回传",
        variable=auto_reply_var,
        bg=card_bg,
        activebackground=card_bg,
        fg=text_secondary,
        selectcolor=surface_bg,
        font=font_small,
        bd=0,
        highlightthickness=0,
        cursor="hand2",
    )
    reply_chk.pack(side="left", padx=(s(6), 0))

    full_access_chk = tk.Checkbutton(
        footer,
        text="全权限",
        variable=full_access_var,
        command=_on_toggle_full_access,
        bg=card_bg,
        activebackground=card_bg,
        fg=text_secondary,
        selectcolor=surface_bg,
        font=font_small,
        bd=0,
        highlightthickness=0,
        cursor="hand2",
    )
    full_access_chk.pack(side="left", padx=(s(4), 0))

    drawer_reply_chk = tk.Checkbutton(
        ai_drawer,
        text="回传",
        variable=auto_reply_var,
        bg="#EEF1F6",
        activebackground="#EEF1F6",
        fg=text_secondary,
        selectcolor=surface_bg,
        font=font_small,
        bd=0,
        highlightthickness=0,
        cursor="hand2",
    )
    drawer_reply_chk.pack(side="left", padx=(8, 0))

    drawer_full_access_chk = tk.Checkbutton(
        ai_drawer,
        text="全权限",
        variable=full_access_var,
        command=_on_toggle_full_access,
        bg="#EEF1F6",
        activebackground="#EEF1F6",
        fg=text_secondary,
        selectcolor=surface_bg,
        font=font_small,
        bd=0,
        highlightthickness=0,
        cursor="hand2",
    )
    drawer_full_access_chk.pack(side="left", padx=(6, 0))

    # Left (reading mode): subtle 转给 AI toggle
    escalate_lbl = tk.Label(
        footer,
        text="转给 AI ▾",
        bg=card_bg,
        fg=text_muted,
        font=font_small,
        padx=4,
        pady=4,
        cursor="hand2",
    )
    escalate_lbl.bind("<Enter>", lambda _e: escalate_lbl.configure(fg=text_primary))
    escalate_lbl.bind("<Leave>", lambda _e: escalate_lbl.configure(fg=text_muted))

    def toggle_ai_drawer(_event: Any = None) -> None:
        state["ai_drawer_open"] = not state["ai_drawer_open"]
        if state["ai_drawer_open"]:
            escalate_lbl.configure(text="收起 AI ▴")
            if not ai_drawer.winfo_ismapped():
                ai_drawer.pack(fill="x", pady=(0, 6))
        else:
            escalate_lbl.configure(text="转给 AI ▾")
            if ai_drawer.winfo_ismapped():
                ai_drawer.pack_forget()
        root.update_idletasks()
        position_bottom_right()

    escalate_lbl.bind("<ButtonRelease-1>", toggle_ai_drawer)

    # Right: Primary rounded button + Copy subtle rounded button
    def current_card() -> dict[str, Any] | None:
        if not state["cards"]:
            return None
        idx = max(0, min(state["index"], len(state["cards"]) - 1))
        state["index"] = idx
        return state["cards"][idx]

    def set_notice(text: str, color: str = "#15803D") -> None:
        if text:
            notice_lbl.configure(text=text, fg=color)
            if not notice_lbl.winfo_ismapped():
                notice_lbl.pack(fill="x", pady=(0, 4))
        else:
            if notice_lbl.winfo_ismapped():
                notice_lbl.pack_forget()
        root.update_idletasks()
        position_bottom_right()

    def remove_current_card() -> None:
        if not state["cards"]:
            root.destroy()
            return
        state["cards"].pop(state["index"])
        if not state["cards"]:
            root.destroy()
            return
        state["index"] = min(state["index"], len(state["cards"]) - 1)
        render_card()

    def remove_card_by_key(event_key: str) -> None:
        clean_key = str(event_key or "").strip()
        if not clean_key:
            remove_current_card()
            return
        idx = next(
            (i for i, card in enumerate(state["cards"]) if str(card.get("event_key") or "").strip() == clean_key),
            None,
        )
        if idx is None:
            if not state["cards"]:
                root.destroy()
            return
        state["cards"].pop(idx)
        if not state["cards"]:
            root.destroy()
            return
        if state["index"] > idx:
            state["index"] -= 1
        state["index"] = max(0, min(state["index"], len(state["cards"]) - 1))
        render_card()

    def on_dismiss_current() -> None:
        item = current_card()
        if item is None:
            root.destroy()
            return
        ek = str(item.get("event_key") or "").strip()
        notif = item.get("notification") or {}
        if ek:
            state["dismissed_keys"].add(ek)
            post_action(
                {
                    "action": "dismiss",
                    "event_key": ek,
                    "event_type": str(notif.get("event_type") or ""),
                    "handoff_id": str(notif.get("handoff_id") or ""),
                }
            )
        remove_card_by_key(ek)

    # Never wipe unread cards at once when multiple cards are queued: closing only dismisses current page.
    root.protocol("WM_DELETE_WINDOW", on_dismiss_current)

    def on_copy() -> None:
        item = current_card()
        if item is None:
            return
        notif = item.get("notification") or {}
        if notif.get("event_type") == "conflict_review_request":
            rec_mode = str(notif.get("recommended_mode") or "patch")
            alt_mode = "declined" if rec_mode == "ask_ai" else "ai_summary"
            ek = str(item.get("event_key") or "").strip()
            res = post_action(
                {
                    "action": "conflict_respond",
                    "event_key": ek,
                    "review_id": notif.get("review_id", ""),
                    "repo_key": notif.get("repo_key", ""),
                    "workspace_id": notif.get("workspace_id", ""),
                    "files": notif.get("files", []),
                    "requester_user_id": notif.get("requester_user_id", ""),
                    "requester_display_name": notif.get("requester_display_name", ""),
                    "goal": notif.get("goal", ""),
                    "response_mode": alt_mode,
                    "agent": state["selected_agent"],
                    **_cli_permission_payload(),
                }
            )
            if res.get("status") in {"ok", "fallback_clipboard"}:
                if ek:
                    state["dismissed_keys"].add(ek)
                set_notice("已启动本机 AI 查验回传" if alt_mode == "ai_summary" else "已拒绝本次共享", "#15803D")
                root.after(700, lambda k=ek: remove_card_by_key(k))
            else:
                set_notice(f"操作失败：{res.get('reason', 'error')}", "#DC2626")
            return
        if notif.get("event_type") == "reply_preview":
            draft = edit_box.get("1.0", "end").strip()
            copy_text_to_clipboard(draft)
            set_notice("已复制结论", "#15803D")
            return
        res = post_action(
            {
                "action": "copy",
                "event_key": item.get("event_key", ""),
                "event_type": notif.get("event_type", ""),
                "handoff_id": notif.get("handoff_id", ""),
                "reply_id": notif.get("reply_id", ""),
                "workspace_path": state["selected_workspace"],
                "auto_reply": bool(auto_reply_var.get()),
                **_cli_permission_payload(),
            }
        )
        if res.get("status") == "ok":
            ek = str(item.get("event_key") or "").strip()
            if ek:
                state["dismissed_keys"].add(ek)
            set_notice("已复制到剪贴板", "#15803D")
        else:
            set_notice(f"复制失败：{res.get('reason', 'error')}", "#DC2626")

    def on_escalate_to_ai() -> None:
        item = current_card()
        if item is None:
            return
        ek = str(item.get("event_key") or "").strip()
        notif = item.get("notification") or {}
        event_type = str(notif.get("event_type") or "work_intent_handoff")
        if event_type == "work_intent_reply":
            res = post_action(
                {
                    "action": "continue_reply",
                    "event_key": ek,
                    "handoff_id": notif.get("handoff_id", ""),
                    "reply_id": notif.get("reply_id", ""),
                    "agent": state["selected_agent"],
                    "workspace_path": state["selected_workspace"],
                    "force_launch": True,
                    **_cli_permission_payload(),
                }
            )
        else:
            res = post_action(
                {
                    "action": "launch",
                    "event_key": ek,
                    "handoff_id": notif.get("handoff_id", ""),
                    "agent": state["selected_agent"],
                    "mode": "interactive",
                    "workspace_path": state["selected_workspace"],
                    "auto_reply": bool(auto_reply_var.get()),
                    **_cli_permission_payload(),
                }
            )
        if res.get("status") == "ok":
            if res.get("preview"):
                set_notice(f"预览模式：已转交 {state['selected_agent']} 启动可见终端", "#15803D")
            else:
                if ek:
                    state["dismissed_keys"].add(ek)
                remove_card_by_key(ek)
        elif res.get("status") == "fallback_clipboard":
            if ek:
                state["dismissed_keys"].add(ek)
            set_notice("已复制指令并唤起桌面端", "#15803D")
            root.after(1400, lambda k=ek: remove_card_by_key(k))
        elif res.get("status") == "forbidden":
            set_notice("未开启远程 CLI 交互权限，请先开启或取消勾选「回传」", "#B45309")
        else:
            set_notice(f"启动失败：{res.get('reason', 'error')}", "#DC2626")

    drawer_launch_btn = _PillButton(
        ai_drawer,
        tk=tk,
        text="启动 AI",
        command=on_escalate_to_ai,
        bg_parent="#EEF1F6",
        fill=accent_fill,
        hover_fill=accent_hover,
        fg="#FFFFFF",
        width=s(68),
        height=s(26),
        radius=s(6),
        font=font_small,
        min_pad_x=s(20),
    )
    drawer_launch_btn.pack(side="right")

    def on_primary() -> None:
        item = current_card()
        if item is None:
            return
        ek = str(item.get("event_key") or "").strip()
        notif = item.get("notification") or {}
        event_type = str(notif.get("event_type") or "work_intent_handoff")

        if _is_reading_card(notif):
            res = post_action(
                {
                    "action": "acknowledge",
                    "event_key": ek,
                    "event_type": event_type,
                    "handoff_id": notif.get("handoff_id", ""),
                }
            )
            if res.get("status") == "ok":
                if ek:
                    state["dismissed_keys"].add(ek)
                remove_card_by_key(ek)
            else:
                set_notice(f"操作失败：{res.get('reason', 'error')}", "#DC2626")
            return

        if event_type == "conflict_review_request":
            rec_mode = str(notif.get("recommended_mode") or "patch")
            resp_mode = "ai_summary" if rec_mode == "ask_ai" else "patch"
            res = post_action(
                {
                    "action": "conflict_respond",
                    "event_key": ek,
                    "review_id": notif.get("review_id", ""),
                    "repo_key": notif.get("repo_key", ""),
                    "workspace_id": notif.get("workspace_id", ""),
                    "files": notif.get("files", []),
                    "requester_user_id": notif.get("requester_user_id", ""),
                    "requester_display_name": notif.get("requester_display_name", ""),
                    "goal": notif.get("goal", ""),
                    "response_mode": resp_mode,
                    "remember_grant": bool(auto_reply_var.get()),
                    "agent": state["selected_agent"],
                    **_cli_permission_payload(),
                }
            )
            if res.get("status") in {"ok", "fallback_clipboard"}:
                if ek:
                    state["dismissed_keys"].add(ek)
                msg = "已启动本机 AI 查验回传" if resp_mode == "ai_summary" else "已发送差异补丁给对方预审"
                set_notice(msg, "#15803D")
                root.after(700, lambda k=ek: remove_card_by_key(k))
            else:
                set_notice(f"预审回传失败：{res.get('reason', 'error')}", "#DC2626")
            return

        if event_type == "reply_preview":
            edited = edit_box.get("1.0", "end").strip()
            res = post_action(
                {
                    "action": "confirm_reply",
                    "event_key": ek,
                    "handoff_id": notif.get("handoff_id", ""),
                    "summary": edited[:1800],
                    "details": edited,
                    "execution_agent": notif.get("execution_agent", ""),
                    "execution_mode": notif.get("execution_mode", ""),
                    "remote_session_id": notif.get("remote_session_id", ""),
                    "audit_prompt_sha256": notif.get("audit_prompt_sha256", ""),
                }
            )
            if res.get("status") == "ok":
                if ek:
                    state["dismissed_keys"].add(ek)
                remove_card_by_key(ek)
            else:
                set_notice(f"回传失败：{res.get('reason', 'error')}", "#DC2626")
            return

        if event_type == "work_intent_reply":
            res = post_action(
                {
                    "action": "continue_reply",
                    "event_key": ek,
                    "handoff_id": notif.get("handoff_id", ""),
                    "reply_id": notif.get("reply_id", ""),
                    "agent": state["selected_agent"],
                    "workspace_path": state["selected_workspace"],
                    **_cli_permission_payload(),
                }
            )
            if res.get("status") in {"ok", "fallback_clipboard", "hook_armed"}:
                if ek:
                    state["dismissed_keys"].add(ek)
                if res.get("status") == "fallback_clipboard":
                    set_notice("已复制并挂载原对话 Hook，切回原对话继续即可", "#15803D")
                    root.after(1400, lambda k=ek: remove_card_by_key(k))
                else:
                    remove_card_by_key(ek)
            else:
                set_notice(f"续接失败：{res.get('reason', 'error')}", "#DC2626")
            return

        collab_mode = str(notif.get("collaboration_mode") or "handoff")
        exec_mode = "quick_query" if collab_mode == "quick_query" else "interactive"
        res = post_action(
            {
                "action": "launch",
                "event_key": ek,
                "handoff_id": notif.get("handoff_id", ""),
                "agent": state["selected_agent"],
                "mode": exec_mode,
                "workspace_path": state["selected_workspace"],
                "auto_reply": bool(auto_reply_var.get()),
                **_cli_permission_payload(),
            }
        )
        if res.get("status") == "ok":
            if res.get("preview"):
                set_notice(f"预览模式：将以 {state['selected_agent']} 启动可见终端", "#15803D")
            else:
                if ek:
                    state["dismissed_keys"].add(ek)
                remove_card_by_key(ek)
        elif res.get("status") == "fallback_clipboard":
            if ek:
                state["dismissed_keys"].add(ek)
            set_notice("已复制指令并唤起桌面端", "#15803D")
            root.after(1400, lambda k=ek: remove_card_by_key(k))
        elif res.get("status") == "forbidden":
            set_notice("未开启远程 CLI 交互权限，请先开启或点「复制」", "#B45309")
        else:
            set_notice(f"启动失败：{res.get('reason', 'error')}", "#DC2626")

    def on_open_workbench(_event: Any = None) -> None:
        item = current_card()
        if item is None:
            return
        notif = item.get("notification") or {}
        if open_notification_in_workbench(notif):
            ek = str(item.get("event_key") or "").strip()
            if ek:
                state["dismissed_keys"].add(ek)
                remove_card_by_key(ek)
        else:
            set_notice("未找到桌面工作台程序（shared-context-workbench.exe）", "#FBBF24")

    title_lbl.bind("<Enter>", lambda _e: title_lbl.configure(fg="#818CF8"))
    title_lbl.bind("<Leave>", lambda _e: title_lbl.configure(fg=text_primary))
    title_lbl.bind("<ButtonRelease-1>", on_open_workbench)
    body_lbl.bind("<ButtonRelease-1>", on_open_workbench)

    primary_btn = _PillButton(
        right_actions,
        tk=tk,
        text="启动",
        command=on_primary,
        bg_parent=card_bg,
        fill=accent_fill,
        hover_fill=accent_hover,
        fg="#FFFFFF",
        width=s(66),
        height=s(28),
        radius=s(7),
        font=font_btn,
        min_pad_x=s(22),
    )
    primary_btn.pack(side="right")

    workbench_btn = _PillButton(
        right_actions,
        tk=tk,
        text="工作台",
        command=on_open_workbench,
        bg_parent=card_bg,
        fill=surface_bg,
        hover_fill="#222B3D",
        fg=text_primary,
        outline=border_col,
        width=s(62),
        height=s(28),
        radius=s(7),
        font=font_body,
        min_pad_x=s(20),
    )
    workbench_btn.pack(side="right", padx=(0, s(6)))

    copy_btn = _PillButton(
        right_actions,
        tk=tk,
        text="复制",
        command=on_copy,
        bg_parent=card_bg,
        fill=surface_bg,
        hover_fill="#222B3D",
        fg=text_secondary,
        outline=border_col,
        width=s(54),
        height=s(28),
        radius=s(7),
        font=font_body,
        min_pad_x=s(20),
    )
    copy_btn.pack(side="right", padx=(0, s(6)))

    def on_prev(_event: Any = None) -> None:
        if state["cards"]:
            state["index"] = (state["index"] - 1) % len(state["cards"])
            render_card()

    def on_next(_event: Any = None) -> None:
        if state["cards"]:
            state["index"] = (state["index"] + 1) % len(state["cards"])
            render_card()

    prev_lbl.bind("<ButtonRelease-1>", on_prev)
    next_lbl.bind("<ButtonRelease-1>", on_next)

    def position_bottom_right() -> None:
        left, top, right, bottom = _windows_work_area()
        work_w = max(s(400), right - left)
        base_w = int(state["card_width"])
        req_w = max(
            base_w,
            footer.winfo_reqwidth() + s(8),
            header.winfo_reqwidth() + s(8),
            ai_drawer.winfo_reqwidth() + s(36) if ai_drawer.winfo_ismapped() else 0,
        )
        w = min(work_w - s(32), req_w)
        wrap_w = max(s(220), w - s(36))
        if int(title_lbl.cget("wraplength")) != wrap_w:
            title_lbl.configure(wraplength=wrap_w)
            subtitle_lbl.configure(wraplength=wrap_w)
            body_lbl.configure(wraplength=wrap_w)
            notice_lbl.configure(wraplength=wrap_w)
            root.update_idletasks()
        if state["reading_mode"]:
            h = max(s(300), min(s(560), root.winfo_reqheight()))
        else:
            h = max(s(168), min(s(340), root.winfo_reqheight()))
        x = right - w - s(16)
        y = bottom - h - s(16)
        root.geometry(f"{w}x{h}+{x}+{y}")

    def truncate_summary(text: str, limit: int = 128) -> str:
        cleaned = " ".join(str(text or "").split())
        if len(cleaned) <= limit:
            return cleaned
        return cleaned[: limit - 1].rstrip() + "…"

    def estimate_reading_lines(text: str) -> int:
        total = 0
        for line in str(text or "").splitlines() or [""]:
            total += max(1, (len(line) + 33) // 34)
        return max(5, min(14, total + 1))

    def render_card() -> None:
        item = current_card()
        if item is None:
            root.destroy()
            return
        notif = item.get("notification") or {}
        event_type = str(notif.get("event_type") or "work_intent_handoff")
        reading_mode = _is_reading_card(notif)
        state["reading_mode"] = reading_mode
        state["card_width"] = reading_width if reading_mode else compact_width
        state["ai_drawer_open"] = False

        wrap_w = state["card_width"] - 36
        title_lbl.configure(
            font=font_title_lg if reading_mode else font_title,
            wraplength=wrap_w,
        )
        subtitle_lbl.configure(wraplength=wrap_w)
        body_lbl.configure(wraplength=wrap_w)
        notice_lbl.configure(wraplength=wrap_w)

        tag_text, tag_bg, tag_fg = _card_tag(item)
        tag_lbl.configure(text=tag_text, bg=tag_bg, fg=tag_fg)

        total = len(state["cards"])
        if total > 1:
            count_lbl.configure(text=f"{state['index'] + 1} / {total}")
            if not pager_frame.winfo_ismapped():
                pager_frame.pack(side="right", padx=(0, s(6)))
        elif pager_frame.winfo_ismapped():
            pager_frame.pack_forget()

        # Resolve workspace quietly into top-right subtle chip
        target_ws_id = str(notif.get("workspace_id") or "")
        matched_path = str(notif.get("matched_workspace_path") or "")
        matched_name = ""
        for ws in state["workspaces"]:
            ws_id = str(ws.get("workspace_id") or "")
            ws_path = str(ws.get("root_path") or "")
            ws_name = str(ws.get("display_name") or Path(ws_path).name or ws_id)
            if (target_ws_id and ws_id == target_ws_id) or (not matched_path and ws_path):
                matched_path = ws_path
                matched_name = ws_name
                if target_ws_id and ws_id == target_ws_id:
                    break
        if not matched_name and matched_path:
            matched_name = Path(matched_path).name
        state["selected_workspace"] = matched_path or str(Path.cwd())
        suffix = " ▾" if len(state["workspaces"]) > 1 else ""
        ws_chip.configure(text=(f"{matched_name}{suffix}" if matched_name else ""))

        rebuild_agent_pills()
        set_notice("")

        # Reset conditional sections cleanly before packing active card layout
        for w in (subtitle_lbl, body_lbl, reading_border, quick_reply_wrap, ai_drawer, edit_box):
            if w.winfo_ismapped():
                w.pack_forget()
        for w in (seg_frame, reply_chk, full_access_chk, escalate_lbl):
            if w.winfo_ismapped():
                w.pack_forget()
        escalate_lbl.configure(text="转给 AI ▾")
        reply_chk.configure(text="自动回传")
        copy_btn.set_text("复制", width=s(54))

        if reading_mode:
            if event_type == "conflict_review_result":
                peer_name = str(notif.get("peer_display_name") or notif.get("peer_user_id") or "同事")
                sender_lbl.configure(text=peer_name)
                title_lbl.configure(text=f"{peer_name} 已响应冲突预审 ({notif.get('repo_name') or ''})")
                subtitle_lbl.configure(
                    text=f"预审单：{notif.get('review_id', '')} · 方式：{notif.get('response_mode', '')} · 状态：{notif.get('review_status', '')}"
                )
                subtitle_lbl.pack(fill="x", pady=(0, 6))
                full_body = str(
                    notif.get("summary_preview")
                    or notif.get("note")
                    or "对方已回传冲突预审结果，可在 Agent 或 CLI 中查看最新合并结论。"
                ).strip()
                reading_text.configure(height=estimate_reading_lines(full_body))
                reading_text.delete("1.0", "end")
                reading_text.insert("1.0", full_body)
                reading_text.yview_moveto(0.0)
                reading_border.pack(fill="both", expand=True, pady=(2, 8))
                primary_btn.set_text("知道了", width=s(72))
                copy_btn.set_text("复制", width=s(54))
                root.update_idletasks()
                position_bottom_right()
                return
            if event_type == "work_intent_reply":
                sender = str(notif.get("author_display_name") or notif.get("author_user_id") or "同事")
                sender_lbl.configure(text=sender)
                parent_title = str(notif.get("handoff_title") or "").strip()
                title_lbl.configure(text=f"{sender} 回复了消息")
                if parent_title:
                    subtitle_lbl.configure(text=f"关于：{parent_title}")
                    subtitle_lbl.pack(fill="x", pady=(0, 6))
                full_body = str(notif.get("details") or notif.get("summary") or "").strip()
                if drawer_reply_chk.winfo_ismapped():
                    drawer_reply_chk.pack_forget()
                drawer_launch_btn.set_text("续接 AI", width=s(68))
            else:
                sender = str(notif.get("sender_display_name") or notif.get("sender_user_id") or "同事")
                sender_lbl.configure(text=sender)
                title_lbl.configure(text=str(notif.get("title") or "收到一条消息"))
                full_body = str(
                    notif.get("body_text")
                    or notif.get("goal")
                    or notif.get("next_action")
                    or ""
                ).strip()
                auto_reply_var.set(False)
                if not drawer_reply_chk.winfo_ismapped():
                    drawer_reply_chk.pack(side="left", padx=(s(8), 0))
                drawer_launch_btn.set_text("启动 AI", width=s(68))

            reading_text.configure(height=estimate_reading_lines(full_body))
            reading_text.delete("1.0", "end")
            reading_text.insert("1.0", full_body)
            reading_text.yview_moveto(0.0)
            reading_border.pack(fill="both", expand=True, pady=(2, 8))

            _reset_quick_reply_input(f"回复 {sender}…")
            quick_reply_wrap.pack(fill="x", pady=(0, 6))

            escalate_lbl.pack(side="left")
            primary_btn.set_text("知道了", width=s(72))
        elif event_type == "conflict_review_request":
            body_lbl.pack(fill="x", pady=(0, 6))
            requester = str(notif.get("requester_display_name") or notif.get("requester_user_id") or "同事")
            repo_name = str(notif.get("repo_name") or "")
            files_list = [str(f) for f in (notif.get("files") or [])]
            total_users = int(notif.get("involved_total_users") or 2)
            sender_lbl.configure(text=requester)
            title_lbl.configure(
                text=f"{requester} 请求冲突预审：{len(files_list)} 个重合文件"
                + (f" ({repo_name})" if repo_name else "")
            )
            preview_files = ", ".join(files_list[:4]) + (f" 等 {len(files_list)} 个" if len(files_list) > 4 else "")
            multi_note = f"（共 {total_users} 人涉及）" if total_users > 2 else ""
            goal_text = str(notif.get("goal") or "").strip()
            body_parts = [f"重合文件：{preview_files}{multi_note}"]
            if goal_text:
                body_parts.append(f"对方目标：{truncate_summary(goal_text, 90)}")
            body_lbl.configure(text="\n".join(body_parts))
            _reset_quick_reply_input("暂不共享？输入备注回复对方…")
            quick_reply_wrap.pack(fill="x", pady=(0, 6))
            rec_mode = str(notif.get("recommended_mode") or "patch")
            if rec_mode == "ask_ai":
                seg_frame.pack(side="left")
                full_access_chk.pack(side="left", padx=(s(4), 0))
                primary_btn.set_text("AI查验回复", width=s(86))
                copy_btn.set_text("暂不共享", width=s(70))
            else:
                auto_reply_var.set(False)
                reply_chk.configure(text="2h免确认")
                reply_chk.pack(side="left", padx=(s(4), 0))
                primary_btn.set_text("发Diff预审", width=s(86))
                copy_btn.set_text("AI查验", width=s(64))
        elif event_type == "reply_preview":
            sender_lbl.configure(text="回传确认")
            title_lbl.configure(text="确认发送给发起人的结论")
            edit_box.pack(fill="x", pady=(0, 6))
            edit_box.delete("1.0", "end")
            edit_box.insert("1.0", str(notif.get("draft_reply") or ""))
            primary_btn.set_text("发送", width=s(64))
        elif event_type == "work_intent_reply":
            body_lbl.pack(fill="x", pady=(0, 8))
            author = str(notif.get("author_display_name") or notif.get("author_user_id") or "同事")
            sender_lbl.configure(text=author)
            title_lbl.configure(text=str(notif.get("handoff_title") or "收到协作回传"))
            body_lbl.configure(text=truncate_summary(str(notif.get("summary") or notif.get("details") or "")))
            seg_frame.pack(side="left")
            full_access_chk.pack(side="left", padx=(s(4), 0))
            origin = notif.get("origin_session") or {}
            origin_agent = str(origin.get("agent") or "")
            origin_sid = str(origin.get("session_id") or "")
            if origin_sid and origin_agent in {"codex", "claude-code", "codemaker"}:
                primary_btn.set_text("续上对话", width=s(76))
            elif origin_sid:
                set_notice("已挂载原对话，切回原窗口发送任意消息即可续接", "#15803D")
                primary_btn.set_text("复制续接", width=s(76))
            else:
                primary_btn.set_text("继续", width=s(64))
        else:
            reply_chk.configure(text="自动回传")
            copy_btn.set_text("复制", width=s(54))
            body_lbl.pack(fill="x", pady=(0, 8))
            sender = str(notif.get("sender_display_name") or notif.get("sender_user_id") or "同事")
            sender_lbl.configure(text=sender)
            title_lbl.configure(text=str(notif.get("title") or "收到一条协作"))
            summary = str(notif.get("goal") or notif.get("next_action") or "").strip()
            bundle = notif.get("change_bundle") if isinstance(notif.get("change_bundle"), dict) else None
            if bundle:
                b_files = int(bundle.get("total_files") or 0)
                b_patch = int(bundle.get("patch_files") or 0)
                b_xls = int(bundle.get("excel_diff_files") or 0)
                b_blob = int(bundle.get("blob_files") or 0)
                bundle_tag = f"📦 变更包：{b_files} 文件（补丁 {b_patch} · 表差异 {b_xls} · 原件 {b_blob}）"
                body_lbl.configure(text=f"{truncate_summary(summary, 92)}\n{bundle_tag}")
            else:
                body_lbl.configure(text=truncate_summary(summary))
            seg_frame.pack(side="left")
            reply_chk.pack(side="left", padx=(s(6), 0))
            full_access_chk.pack(side="left", padx=(s(4), 0))
            collab_mode = str(notif.get("collaboration_mode") or "handoff")
            auto_reply_var.set(collab_mode in {"quick_query", "collaborate"})
            has_thread_session = bool(notif.get("local_thread_session_id"))
            if not state["remote_interaction_enabled"] and collab_mode in {"quick_query", "collaborate"}:
                set_notice("未开启远程 CLI 交互权限（可先点「复制」）", "#B45309")
            primary_btn.set_text(
                "续上对话" if has_thread_session else "启动",
                width=s(76 if has_thread_session else 64),
            )

        root.update_idletasks()
        position_bottom_right()

    def poll_new_cards() -> None:
        if preview_items is not None:
            return
        latest = fetch_pending()
        if latest.get("status") == "ok":
            state["remote_interaction_enabled"] = bool(
                latest.get("remote_agent_interaction_enabled", state["remote_interaction_enabled"])
            )
            existing_keys = {c.get("event_key") for c in state["cards"]}
            dismissed_keys = state["dismissed_keys"]
            new_items = [
                item for item in (latest.get("items") or [])
                if item.get("event_key") not in existing_keys
                and item.get("event_key") not in dismissed_keys
            ]
            if new_items:
                focused = root.focus_get()
                if focused in {quick_reply_entry, edit_box}:
                    state["cards"].extend(new_items)
                    total = len(state["cards"])
                    if total > 1:
                        count_lbl.configure(text=f"{state['index'] + 1} / {total}")
                        if not pager_frame.winfo_ismapped():
                            pager_frame.pack(side="right", padx=(0, s(6)))
                        root.update_idletasks()
                        position_bottom_right()
                else:
                    state["cards"] = list(new_items) + list(state["cards"])
                    state["index"] = 0
                    render_card()
        root.after(2000, poll_new_cards)

    render_card()
    root.update_idletasks()
    try:
        user32 = ctypes.WinDLL("user32")
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        hwnd = int(user32.GetParent(ctypes.c_void_p(root.winfo_id())) or root.winfo_id())
        _apply_windows_card_style(hwnd)
    except Exception:
        pass
    if auto_close_ms > 0:
        root.after(auto_close_ms, root.destroy)
    elif preview_items is None:
        root.after(2000, poll_new_cards)
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shared-context-notify-popup")
    parser.add_argument("--home", default="")
    parser.add_argument("--team-home", default="")
    parser.add_argument("--sidecar-port", type=int, default=0)
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--auto-close-ms", type=int, default=0)
    args = parser.parse_args(argv)
    home = Path(args.home) if args.home else default_home()
    team_home = Path(args.team_home) if args.team_home else None
    preview_items = None
    if args.preview:
        preview_items = [
            {
                "event_key": "preview-notify-1",
                "notification": {
                    "event_type": "work_intent_handoff",
                    "handoff_id": "work-handoff_preview_notify",
                    "thread_id": "work-handoff_preview_notify",
                    "workspace_id": "shared-context",
                    "sender_user_id": "gz10001",
                    "sender_display_name": "张三",
                    "title": "中央服 CLI 模式改造结论同步",
                    "goal": "已完成本机中央服 LLM 配置改造，现已沿用 member.env 中的 Codex CLI / 个人 API 配置，无需重启即可热切换。",
                    "body_text": (
                        "已完成本机中央服 LLM 配置改造，核心结论如下：\n\n"
                        "1. 中央服 6 条结构化治理与归并链路均已支持 codex_cli 与 responses / chat_completions，直接沿用你在 Unity 设置里的个人模式。\n"
                        "2. Windows 后台启动 Broker 时会自动透传 SHARED_CONTEXT_CODEX_CLI_HINT，避免脱离控制台进程找不到 codex.exe。\n"
                        "3. 已内置并发限制（默认最多 2 个 CLI 子进程），防止后台治理并发打满本机资源。\n\n"
                        "要点：\n"
                        "• 自动化测试 186/186 全部通过\n"
                        "• 真机 /doctor/llm 实测通过（gpt-6.3-astra-youdao-hc，耗时 ~10.8s）\n"
                        "• 后续你在 Unity 里切回 DeepSeek / 个人 API 时中央服会立刻跟随生效\n\n"
                        "注意：如果你这边联调时遇到任何异常，直接在下方回复我即可。"
                    ),
                    "intent_type": "general_intent",
                    "collaboration_mode": "notify",
                },
            },
            {
                "event_key": "preview-human-reply-2",
                "notification": {
                    "event_type": "work_intent_reply",
                    "reply_id": "work-reply_preview_human",
                    "handoff_id": "work-handoff_preview_notify",
                    "thread_id": "work-handoff_preview_notify",
                    "workspace_id": "shared-context",
                    "author_user_id": "gz10002",
                    "author_display_name": "李四",
                    "handoff_title": "中央服 CLI 模式改造结论同步",
                    "collaboration_mode": "notify",
                    "execution_mode": "human_message",
                    "summary": "收到，我这边验证了一下拉起和回传都很稳，不过想确认一下 Windows 10 环境下圆角边框会不会报错？",
                    "details": (
                        "收到，我这边刚在测试机验证了一下，整体非常顺畅！\n\n"
                        "有两点想顺便确认一下：\n"
                        "• Windows 10 环境没有 DWM 圆角 API，会不会降级正常显示？\n"
                        "• 后面要不要再加一个「全部已读」？"
                    ),
                },
            },
            {
                "event_key": "preview-handoff-3",
                "notification": {
                    "event_type": "work_intent_handoff",
                    "handoff_id": "work-handoff_preview01",
                    "thread_id": "work-handoff_preview01",
                    "workspace_id": "shared-context",
                    "sender_user_id": "gz10001",
                    "sender_display_name": "张三",
                    "title": "请帮我查一下本机联调配置并确认状态",
                    "goal": "确认当前工程下的本地服务端口和日志是否存在报错，查清后把结论回传给我继续定位。",
                    "intent_type": "general_intent",
                    "collaboration_mode": "collaborate",
                },
            },
        ]
    return run_popup_app(
        home,
        team_home=team_home,
        sidecar_port=int(args.sidecar_port or 0),
        preview_items=preview_items,
        auto_close_ms=args.auto_close_ms,
    )


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
