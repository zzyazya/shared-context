from __future__ import annotations

import json
import os
import sys


def main() -> int:
    from .hook_adapter import configure_utf8_stdio

    configure_utf8_stdio()
    os.environ["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"] = "0"
    arguments = sys.argv[1:]
    mode = arguments.pop(0) if arguments else "info"
    if mode == "hook":
        try:
            from .hook_adapter import main as hook_main

            return hook_main(arguments)
        except Exception:
            print(json.dumps({"continue": True}))
            return 0
    if mode == "info":
        from .runtime_launch import distribution_root

        print((distribution_root() / "client-release.json").read_text(encoding="utf-8"))
        return 0
    if mode == "mcp":
        from .mcp.server import main as mcp_main

        mcp_main()
        return 0
    if mode == "prepare":
        from .member_install import main as prepare_main

        return prepare_main(arguments)
    if mode == "settings":
        from .member_settings import main as settings_main

        return settings_main(arguments)
    if mode == "cleanup":
        from .maintenance import main as cleanup_main

        return cleanup_main(arguments)
    if mode == "notify-popup":
        from .plugin.desktop_notifier import main as popup_main

        return popup_main(arguments)
    if mode == "cli":
        from .cli import build_parser, main as cli_main

        parsed = build_parser().parse_args(arguments)
        allowed = parsed.command in {"service", "serve", "config", "conflict"}
        if parsed.command in {"service", "serve"}:
            allowed = parsed.mode == "sidecar"
        if not allowed:
            print(json.dumps({"status": "forbidden", "reason": "member_management_command_not_available"}))
            return 1
        return cli_main(arguments)
    print(json.dumps({"status": "invalid_request", "reason": "member_entry_mode_invalid"}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
