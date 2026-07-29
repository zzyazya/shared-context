from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .plugin.hook_adapter import (
    infer_workspace_path,
    next_observed_order,
    no_op_hook_output,
    normalize_agent_hook,
)
from .plugin.sidecar import LocalSidecar
from .plugin.state import LocalState
from .plugin.window_activity import WindowActivityTracker
from .contracts.utils import now_iso, utf8_safe_json_value


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(prog="shared-context-hook-adapter")
    parser.add_argument("--agent", required=True)
    parser.add_argument("--event", required=True)
    parser.add_argument("--workspace-path", default="")
    parser.add_argument("--home", default="")
    parser.add_argument("--team-home", default="")
    parser.add_argument("--print-result", action="store_true")
    args = parser.parse_args(argv)

    hook_observed_order = next_observed_order()
    raw_text = sys.stdin.read()
    payload = parse_stdin_json(raw_text)
    result: dict[str, Any]
    sidecar: LocalSidecar | None = None
    early_activity: dict[str, Any] = {"status": "not_attempted", "pre_recorded": False}
    try:
        early_activity = record_hook_activity_early(
            home=Path(args.home) if args.home else None,
            team_home=Path(args.team_home) if args.team_home else None,
            agent_name=args.agent,
            native_hook_event=args.event,
            payload=payload,
            workspace_path=args.workspace_path,
            observed_order=hook_observed_order,
        )
    except Exception as exc:
        early_activity = {
            "status": "activity_record_error",
            "pre_recorded": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    try:
        sidecar = LocalSidecar(Path(args.home) if args.home else None, Path(args.team_home) if args.team_home else None)
        result = sidecar.emit_agent_hook_events(
            agent_name=args.agent,
            native_hook_event=args.event,
            raw_input=payload,
            workspace_path=args.workspace_path,
            window_activity_pre_recorded=bool(early_activity.get("pre_recorded")),
            observed_order=hook_observed_order,
        )
    except Exception as exc:
        result = {"status": "hook_adapter_error", "error_type": type(exc).__name__, "error": str(exc)}
    result["early_window_activity"] = early_activity
    emit_hook_diagnostics(sidecar, args.agent, args.event, args.workspace_path, raw_text, payload, result)

    output = result if args.print_result else no_op_hook_output(args.event)
    print(json.dumps(output, ensure_ascii=False))
    return 0


def configure_utf8_stdio() -> None:
    """Use the hook JSON wire encoding instead of the Windows console code page."""

    for stream, errors in (
        (sys.stdin, "replace"),
        (sys.stdout, "backslashreplace"),
        (sys.stderr, "backslashreplace"),
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors=errors)
        except (OSError, ValueError):
            continue


def record_hook_activity_early(
    *,
    home: Path | None,
    team_home: Path | None,
    agent_name: str,
    native_hook_event: str,
    payload: dict[str, Any],
    workspace_path: str,
    observed_order: int | None = None,
) -> dict[str, Any]:
    """Persist generic activity before constructing any Route runtime."""

    state = LocalState(home, team_home)
    if state.get_identity() is None:
        return {"status": "skipped", "reason": "identity_required", "pre_recorded": False}
    inferred = infer_workspace_path(payload, workspace_path)
    workspace = state.find_enabled_hook_workspace(inferred)
    if workspace is None:
        return {
            "status": "skipped",
            "reason": "workspace_not_enabled",
            "pre_recorded": False,
        }
    normalized = normalize_agent_hook(
        agent_name,
        native_hook_event,
        payload,
        workspace.root_path,
        observed_order=observed_order,
    )
    if not normalized:
        return {
            "status": "skipped",
            "reason": "no_normalized_events",
            "pre_recorded": False,
        }
    activity = WindowActivityTracker(state).record(
        workspace,
        normalized[0].payload,
    )
    return {
        "status": "recorded",
        "pre_recorded": True,
        "tracked": bool(activity.get("tracked")),
        "lifecycle_status": str(activity.get("lifecycle_status", "")),
        "active_operation_count": int(
            activity.get("active_operation_count", 0) or 0
        ),
        "raw_text_included": False,
    }


def parse_stdin_json(raw_text: str) -> dict[str, Any]:
    if not raw_text.strip():
        return {}
    try:
        payload = json.loads(raw_text)
    except ValueError:
        file_payload = parse_stdin_json_file(raw_text)
        if file_payload is not None:
            return file_payload
        return {"stdin_parse_error": "invalid_json", "stdin_length": len(raw_text)}
    return (
        utf8_safe_json_value(payload)
        if isinstance(payload, dict)
        else {"stdin_type": type(payload).__name__}
    )


def parse_stdin_json_file(raw_text: str) -> dict[str, Any] | None:
    candidate = raw_text.strip()
    if "\n" in candidate or "\r" in candidate:
        return None
    candidate = candidate.removeprefix("@").strip().strip('"').strip("'")
    if not candidate:
        return None
    if len(candidate) > 512:
        return None
    path = normalize_hook_input_path(candidate)
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return {"stdin_type": type(payload).__name__, "stdin_file_path_used": True}
    payload = utf8_safe_json_value(payload)
    payload["stdin_file_path_used"] = True
    return payload


def normalize_hook_input_path(candidate: str) -> Path | None:
    path = Path(candidate).expanduser()
    if path.is_file():
        return path
    if len(candidate) >= 4 and candidate[0] == "/" and candidate[2] == ":" and candidate[3] in {"/", "\\"}:
        windows_path = Path(candidate[1:]).expanduser()
        if windows_path.is_file():
            return windows_path
    return path


def emit_hook_diagnostics(
    sidecar: LocalSidecar | None,
    agent_name: str,
    native_hook_event: str,
    workspace_path: str,
    raw_stdin: str,
    payload: dict[str, Any],
    result: dict[str, Any],
) -> None:
    diagnostic = hook_diagnostic_payload(agent_name, native_hook_event, workspace_path, raw_stdin, payload, result)
    if sidecar is None:
        return
    try:
        with sidecar.state.store.lock():
            sidecar.state.store.append_jsonl(sidecar.paths.runtime / "hook-adapter-events.jsonl", diagnostic)
    except Exception:
        return


def hook_diagnostic_payload(
    agent_name: str,
    native_hook_event: str,
    workspace_path: str,
    raw_stdin: str,
    payload: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    results = result.get("results", [])
    event_names = sorted({str(item.get("event_name", "")) for item in results if isinstance(item, dict) and item.get("event_name")})
    workspace_ids = sorted({str(item.get("workspace_id", "")) for item in results if isinstance(item, dict) and item.get("workspace_id")})
    workspace_paths = sorted({str(item.get("workspace_path", "")) for item in results if isinstance(item, dict) and item.get("workspace_path")})
    if not workspace_paths and isinstance(result.get("workspace_path"), str):
        workspace_paths = [str(result["workspace_path"])]
    return {
        "schema_version": "hook_adapter_diagnostic.v1",
        "observed_at": now_iso(),
        "agent_name": agent_name,
        "native_hook_event": native_hook_event,
        "workspace_path_arg": workspace_path,
        "stdin_length": len(raw_stdin),
        "payload_keys": sorted(str(key) for key in payload),
        "result_status": str(result.get("status", "")),
        "result_reason": str(result.get("reason") or result.get("error") or ""),
        "error_type": str(result.get("error_type", "")),
        "normalized_event_count": int(result.get("normalized_event_count", 0) or 0),
        "emitted_count": int(result.get("emitted_count", 0) or 0),
        "skipped_count": int(result.get("skipped_count", 0) or 0),
        "event_names": event_names,
        "workspace_ids": workspace_ids,
        "workspace_paths": workspace_paths,
        "early_skipped": bool(result.get("early_skipped", False)),
        "does_not_cache_raw_text": True,
    }


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
