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
        # DWMWA_BORDER_COLOR = 34 (COLORREF 0x00E4DFDC subtle Win11 border)
        border = ctypes.c_uint(0x00E4DFDC)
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


def _card_tag(item: dict[str, Any]) -> tuple[str, str, str]:
    notif = item.get("notification") or {}
    event_type = str(notif.get("event_type") or "")
    if event_type == "work_intent_reply":
        return "回传", "#E8F8EE", "#15803D"
    if event_type == "reply_preview":
        return "确认回传", "#FEF3C7", "#B45309"
    mode = str(notif.get("collaboration_mode") or "handoff")
    intent_type = str(notif.get("intent_type") or "general_intent")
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
    """Crisp, rounded flat button with hover feedback."""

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
    ):
        self.tk = tk
        self.command = command
        self.fill = fill
        self.hover_fill = hover_fill
        self.fg = fg
        self.outline = outline
        self.width = width
        self.height = height
        self.radius = radius
        self.font = font
        self.text = text
        self.enabled = True
        self.canvas = tk.Canvas(
            parent,
            width=width,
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

    def pack(self, **kwargs: Any) -> None:
        self.canvas.pack(**kwargs)

    def set_text(self, text: str, *, width: int | None = None) -> None:
        self.text = text
        if width is not None:
            self.width = width
            self.canvas.configure(width=width)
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
    card_bg = "#F7F8FA"
    surface_bg = "#FFFFFF"
    track_bg = "#ECEEF2"
    border_col = "#DFE3EA"
    text_primary = "#111827"
    text_secondary = "#4B5563"
    text_muted = "#7C8594"
    accent_fill = "#18181B"
    accent_hover = "#2E2E34"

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
            }
        try:
            base_url, token = _sidecar_connection(paths, sidecar_port=sidecar_port)
            return get_json(f"{base_url}/collaboration/pending", token=token, timeout=2.0)
        except Exception:
            return {"status": "error", "items": []}

    def post_action(payload: dict[str, Any]) -> dict[str, Any]:
        if preview_items is not None:
            if payload.get("action") == "copy":
                item = current_card() or {}
                notif = item.get("notification") or {}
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
            return {"status": "ok", "preview": True, "action": payload.get("action")}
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
        # Keep popup clean: show Codex & Antigravity first (plus Claude Code only if installed)
        filtered = [
            a for a in initial["agents"]
            if a.get("agent") in {"codex", "antigravity"} or a.get("cli_available")
        ]
        state["agents"] = filtered[:3] or list(initial["agents"])[:2]
    if initial.get("workspaces"):
        state["workspaces"] = list(initial["workspaces"])
    state["remote_interaction_enabled"] = bool(initial.get("remote_agent_interaction_enabled", False))
    for a in state["agents"]:
        if a.get("cli_available"):
            state["selected_agent"] = str(a.get("agent") or "codex")
            break

    root = tk.Tk()
    root.title("shared-context")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=border_col)

    card_width = 390
    font_sender = ("Microsoft YaHei UI", 9, "bold")
    font_tag = ("Microsoft YaHei UI", 8)
    font_title = ("Microsoft YaHei UI", 10, "bold")
    font_body = ("Microsoft YaHei UI", 9)
    font_small = ("Microsoft YaHei UI", 8)
    font_btn = ("Microsoft YaHei UI", 9, "bold")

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
    mark.create_oval(2, 2, 14, 14, outline="#18181B", width=1.6)
    mark.create_oval(6, 6, 10, 10, fill="#18181B", outline="")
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
    close_lbl.bind("<Enter>", lambda _e: close_lbl.configure(fg=text_primary, bg="#E7EAF0"))
    close_lbl.bind("<Leave>", lambda _e: close_lbl.configure(fg=text_muted, bg=card_bg))
    close_lbl.bind("<ButtonRelease-1>", lambda _e: root.destroy())

    # Queue pager (only packed when >1 card)
    pager_frame = tk.Frame(header, bg=card_bg)
    prev_lbl = tk.Label(pager_frame, text="‹", bg=card_bg, fg=text_muted, font=("Segoe UI", 10), padx=4, cursor="hand2")
    count_lbl = tk.Label(pager_frame, text="", bg=card_bg, fg=text_muted, font=font_small)
    next_lbl = tk.Label(pager_frame, text="›", bg=card_bg, fg=text_muted, font=("Segoe UI", 10), padx=4, cursor="hand2")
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

    # --- Content area (frameless, clean typography just like Fig. 1) ---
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
        wraplength=card_width - 34,
    )
    title_lbl.pack(fill="x", pady=(0, 4))

    body_lbl = tk.Label(
        content,
        text="",
        bg=card_bg,
        fg=text_secondary,
        font=font_body,
        anchor="w",
        justify="left",
        wraplength=card_width - 34,
    )
    body_lbl.pack(fill="x", pady=(0, 8))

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
        wraplength=card_width - 34,
    )

    # --- Bottom control bar (clean segmented agent pill + reply checkbox + copy + primary) ---
    footer = tk.Frame(outer, bg=card_bg, padx=14, pady=11)
    footer.pack(fill="x")

    # Left: segmented agent selector pill
    seg_frame = tk.Frame(footer, bg=track_bg, padx=2, pady=2)
    seg_frame.pack(side="left")

    seg_buttons: list[tuple[str, Any]] = []

    def select_agent(agent_id: str) -> None:
        state["selected_agent"] = agent_id
        refresh_agent_pills()

    def refresh_agent_pills() -> None:
        for aid, lbl in seg_buttons:
            active = aid == state["selected_agent"]
            lbl.configure(
                bg=surface_bg if active else track_bg,
                fg=text_primary if active else text_muted,
                font=("Microsoft YaHei UI", 8, "bold") if active else font_small,
            )

    def rebuild_agent_pills() -> None:
        for child in seg_frame.winfo_children():
            child.destroy()
        seg_buttons.clear()
        for entry in state["agents"]:
            aid = str(entry.get("agent") or "")
            label = str(entry.get("label") or aid)
            lbl = tk.Label(
                seg_frame,
                text=label,
                bg=track_bg,
                fg=text_muted,
                font=font_small,
                padx=9,
                pady=4,
                cursor="hand2",
            )
            lbl.pack(side="left")
            lbl.bind("<ButtonRelease-1>", lambda _e, a=aid: select_agent(a))
            seg_buttons.append((aid, lbl))
        refresh_agent_pills()

    # Compact reply toggle right next to agent switcher
    auto_reply_var = tk.BooleanVar(value=False)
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
    reply_chk.pack(side="left", padx=(8, 0))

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

    def on_copy() -> None:
        item = current_card()
        if item is None:
            return
        notif = item.get("notification") or {}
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
            }
        )
        if res.get("status") == "ok":
            set_notice("已复制到剪贴板", "#15803D")
        else:
            set_notice(f"复制失败：{res.get('reason', 'error')}", "#DC2626")

    def on_primary() -> None:
        item = current_card()
        if item is None:
            return
        notif = item.get("notification") or {}
        event_type = str(notif.get("event_type") or "work_intent_handoff")

        if event_type == "reply_preview":
            edited = edit_box.get("1.0", "end").strip()
            res = post_action(
                {
                    "action": "confirm_reply",
                    "event_key": item.get("event_key", ""),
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
                remove_current_card()
            else:
                set_notice(f"回传失败：{res.get('reason', 'error')}", "#DC2626")
            return

        if event_type == "work_intent_reply":
            res = post_action(
                {
                    "action": "continue_reply",
                    "event_key": item.get("event_key", ""),
                    "handoff_id": notif.get("handoff_id", ""),
                    "reply_id": notif.get("reply_id", ""),
                    "agent": state["selected_agent"],
                    "workspace_path": state["selected_workspace"],
                }
            )
            if res.get("status") in {"ok", "fallback_clipboard", "hook_armed"}:
                if res.get("status") == "fallback_clipboard":
                    set_notice("已复制并挂载原对话 Hook，切回原对话继续即可", "#15803D")
                    root.after(1400, remove_current_card)
                else:
                    remove_current_card()
            else:
                set_notice(f"续接失败：{res.get('reason', 'error')}", "#DC2626")
            return

        collab_mode = str(notif.get("collaboration_mode") or "handoff")
        exec_mode = "quick_query" if collab_mode == "quick_query" else "interactive"
        res = post_action(
            {
                "action": "launch",
                "event_key": item.get("event_key", ""),
                "handoff_id": notif.get("handoff_id", ""),
                "agent": state["selected_agent"],
                "mode": exec_mode,
                "workspace_path": state["selected_workspace"],
                "auto_reply": bool(auto_reply_var.get()),
            }
        )
        if res.get("status") == "ok":
            if res.get("preview"):
                set_notice(f"预览模式：将以 {state['selected_agent']} 启动可见终端", "#15803D")
            else:
                remove_current_card()
        elif res.get("status") == "fallback_clipboard":
            set_notice("已复制指令并唤起桌面端", "#15803D")
            root.after(1400, remove_current_card)
        elif res.get("status") == "forbidden":
            set_notice("未开启远程 CLI 交互权限，请先开启或点「复制」", "#B45309")
        else:
            set_notice(f"启动失败：{res.get('reason', 'error')}", "#DC2626")

    primary_btn = _PillButton(
        footer,
        tk=tk,
        text="启动",
        command=on_primary,
        bg_parent=card_bg,
        fill=accent_fill,
        hover_fill=accent_hover,
        fg="#FFFFFF",
        width=68,
        height=28,
        radius=7,
        font=font_btn,
    )
    primary_btn.pack(side="right")

    copy_btn = _PillButton(
        footer,
        tk=tk,
        text="复制",
        command=on_copy,
        bg_parent=card_bg,
        fill=surface_bg,
        hover_fill="#EEF0F4",
        fg=text_secondary,
        outline=border_col,
        width=54,
        height=28,
        radius=7,
        font=font_body,
    )
    copy_btn.pack(side="right", padx=(0, 6))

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
        _left, _top, right, bottom = _windows_work_area()
        w = card_width
        h = max(168, min(320, root.winfo_reqheight()))
        x = right - w - 16
        y = bottom - h - 16
        root.geometry(f"{w}x{h}+{x}+{y}")

    def truncate_summary(text: str, limit: int = 128) -> str:
        cleaned = " ".join(str(text or "").split())
        if len(cleaned) <= limit:
            return cleaned
        return cleaned[: limit - 1].rstrip() + "…"

    def render_card() -> None:
        item = current_card()
        if item is None:
            root.destroy()
            return
        notif = item.get("notification") or {}
        event_type = str(notif.get("event_type") or "work_intent_handoff")
        tag_text, tag_bg, tag_fg = _card_tag(item)
        tag_lbl.configure(text=tag_text, bg=tag_bg, fg=tag_fg)

        total = len(state["cards"])
        if total > 1:
            count_lbl.configure(text=f"{state['index'] + 1}/{total}")
            if not pager_frame.winfo_ismapped():
                pager_frame.pack(side="right", padx=(0, 6))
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

        if event_type == "reply_preview":
            sender_lbl.configure(text="回传确认")
            title_lbl.configure(text="确认发送给发起人的结论")
            if body_lbl.winfo_ismapped():
                body_lbl.pack_forget()
            if not edit_box.winfo_ismapped():
                edit_box.pack(fill="x", pady=(0, 6))
            edit_box.delete("1.0", "end")
            edit_box.insert("1.0", str(notif.get("draft_reply") or ""))
            if seg_frame.winfo_ismapped():
                seg_frame.pack_forget()
            if reply_chk.winfo_ismapped():
                reply_chk.pack_forget()
            primary_btn.set_text("发送", width=64)
        elif event_type == "work_intent_reply":
            if edit_box.winfo_ismapped():
                edit_box.pack_forget()
            if not body_lbl.winfo_ismapped():
                body_lbl.pack(fill="x", pady=(0, 8))
            author = str(notif.get("author_display_name") or notif.get("author_user_id") or "同事")
            sender_lbl.configure(text=author)
            title_lbl.configure(text=str(notif.get("handoff_title") or "收到协作回传"))
            body_lbl.configure(text=truncate_summary(str(notif.get("summary") or notif.get("details") or "")))
            if not seg_frame.winfo_ismapped():
                seg_frame.pack(side="left")
            if reply_chk.winfo_ismapped():
                reply_chk.pack_forget()
            origin = notif.get("origin_session") or {}
            origin_agent = str(origin.get("agent") or "")
            origin_sid = str(origin.get("session_id") or "")
            if origin_sid and origin_agent in {"codex", "claude-code"}:
                primary_btn.set_text("续上对话", width=76)
            elif origin_sid:
                set_notice("已挂载原对话，切回原窗口发送任意消息即可续接", "#15803D")
                primary_btn.set_text("复制续接", width=76)
            else:
                primary_btn.set_text("继续", width=64)
        else:
            if edit_box.winfo_ismapped():
                edit_box.pack_forget()
            if not body_lbl.winfo_ismapped():
                body_lbl.pack(fill="x", pady=(0, 8))
            sender = str(notif.get("sender_display_name") or notif.get("sender_user_id") or "同事")
            sender_lbl.configure(text=sender)
            title_lbl.configure(text=str(notif.get("title") or "收到一条协作"))
            summary = str(notif.get("goal") or notif.get("next_action") or "").strip()
            body_lbl.configure(text=truncate_summary(summary))
            if not seg_frame.winfo_ismapped():
                seg_frame.pack(side="left")
            if not reply_chk.winfo_ismapped():
                reply_chk.pack(side="left", padx=(8, 0))
            collab_mode = str(notif.get("collaboration_mode") or "handoff")
            auto_reply_var.set(collab_mode in {"quick_query", "collaborate"})
            has_thread_session = bool(notif.get("local_thread_session_id"))
            if not state["remote_interaction_enabled"] and collab_mode in {"quick_query", "collaborate"}:
                set_notice("未开启远程 CLI 交互权限（可先点「复制」）", "#B45309")
            primary_btn.set_text("续上对话" if has_thread_session else "启动", width=74 if has_thread_session else 64)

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
            added = False
            for item in latest.get("items") or []:
                if item.get("event_key") not in existing_keys:
                    state["cards"].append(item)
                    added = True
            if added:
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
                "event_key": "preview-handoff-1",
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
            {
                "event_key": "preview-reply-2",
                "notification": {
                    "event_type": "work_intent_reply",
                    "reply_id": "work-reply_preview02",
                    "handoff_id": "work-handoff_preview01",
                    "thread_id": "work-handoff_preview01",
                    "workspace_id": "shared-context",
                    "author_user_id": "gz10002",
                    "author_display_name": "李四",
                    "handoff_title": "请帮我查一下本机联调配置并确认状态",
                    "summary": "已排查：本机 18765 端口被旧进程占用，重启后健康检查已恢复正常。",
                    "origin_session": {"agent": "codex", "session_id": "11111111-2222-3333-4444-555555555555"},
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
