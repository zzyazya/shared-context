from __future__ import annotations

import os
import sys

from ..contracts.identity import USER_ID_FORMAT

def prompt_user_id(default: str = "") -> str:
    if os.name == "nt" and not os.environ.get("SHARED_CONTEXT_DISABLE_GUI_PROMPT"):
        value = prompt_user_id_tk(default)
        if value:
            return value
    prompt = "shared-context user_id（例如 gz1270）"
    if default:
        prompt += f" [{default}]"
    prompt += ": "
    typed = input(prompt).strip()
    return typed or default


def prompt_user_id_tk(default: str = "") -> str:
    try:
        import tkinter as tk
        from tkinter import simpledialog
    except Exception:
        return ""
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        value = simpledialog.askstring(
            "shared-context",
            f"请输入 shared-context 使用的 user_id（{USER_ID_FORMAT}）",
            initialvalue=default,
            parent=root,
        )
        return (value or "").strip()
    finally:
        root.destroy()
