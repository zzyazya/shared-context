from __future__ import annotations

import os
from pathlib import Path
import sys


MODULE_MODES = {
    "shared_context.cli": "cli",
    "shared_context.mcp.server": "mcp",
    "shared_context.hook_adapter": "hook",
    "shared_context.plugin.desktop_notifier": "notify-popup",
}


def distribution_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def module_command(module: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).resolve()), MODULE_MODES[module]]
    return [str(Path(sys.executable).resolve()), "-m", module]


def agent_command(module: str) -> list[str]:
    executable = os.environ.get("SHARED_CONTEXT_MANAGED_PYTHON", "").strip()
    launcher = os.environ.get("SHARED_CONTEXT_MANAGED_LAUNCHER", "").strip()
    if bool(executable) != bool(launcher):
        raise ValueError("managed_launcher_pair_required")
    if executable:
        for value in (executable, launcher):
            if not Path(value).is_absolute() or not Path(value).is_file():
                raise ValueError("managed_launcher_absolute_file_required")
        return [executable, launcher, MODULE_MODES[module]]
    return module_command(module)
