from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import sys
from typing import Any
from urllib.parse import urlsplit

from .contracts.paths import ContextPaths
from .runtime_launch import distribution_root

REGISTRATION_SCHEMA = "shared_context_broker_host.v1"


def manager_root() -> Path:
    configured = os.environ.get("QZ_MCP_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share"))
    return local / "QZ" / "Mcp"


def local_hostnames() -> set[str]:
    names = {"localhost", "127.0.0.1", "::1"}
    for name in (socket.gethostname(), socket.getfqdn()):
        names.add(name.lower())
        try:
            names.update(item[4][0].lower() for item in socket.getaddrinfo(name, None))
        except OSError:
            pass
    return names


def inspect_registration(registration: dict[str, Any]) -> dict[str, Any]:
    if registration.get("schema") != REGISTRATION_SCHEMA:
        raise ValueError("broker_host_registration_invalid")
    home = Path(registration["home"]).resolve()
    team = Path(registration["team_home"]).resolve()
    if not home.is_dir() or not team.is_dir():
        raise ValueError("broker_host_state_missing")
    config = json.loads((home / "config.json").read_text(encoding="utf-8-sig"))
    central = config.get("central", {})
    url = str(central.get("url", "")).strip()
    parsed = urlsplit(url)
    if (
        parsed.scheme != "http" or not parsed.hostname
        or (
            parsed.hostname.lower() not in {"localhost", "127.0.0.1", "::1"}
            and parsed.hostname.lower() not in local_hostnames()
        )
        or parsed.username or parsed.password or parsed.query or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ValueError("broker_host_central_url_not_local")
    return {
        "home": str(home), "team_home": str(team), "central_url": url,
        "host": registration.get("bind_host", "0.0.0.0"),
        "port": parsed.port or 80,
    }


def register_host(
    home: Path, team_home: Path | None = None,
    root: Path | None = None, bind_host: str = "0.0.0.0",
) -> dict[str, Any]:
    if getattr(sys, "frozen", False):
        raise ValueError("broker_host_source_runtime_required")
    paths = ContextPaths(home, team_home)
    source = distribution_root()
    if not (source / "src/shared_context/central/http_server.py").is_file():
        raise ValueError("broker_host_source_runtime_required")
    if bind_host not in {"0.0.0.0", "127.0.0.1", "::", "::1"} and bind_host not in local_hostnames():
        raise ValueError("broker_host_bind_address_invalid")
    registration = {
        "schema": REGISTRATION_SCHEMA,
        "python": str(Path(sys.executable).resolve()),
        "source_root": str(source),
        "home": str(paths.root), "team_home": str(paths.team_root),
        "bind_host": bind_host,
    }
    inspect_registration(registration)
    path = (root or manager_root()) / "broker-host.json"
    if path.is_file():
        previous = json.loads(path.read_text(encoding="utf-8"))
        if (
            Path(previous.get("home", "")).resolve() != paths.root
            or Path(previous.get("team_home", "")).resolve() != paths.team_root
        ):
            raise ValueError("broker_host_registration_conflict")
        if previous == registration:
            return {"status": "ok", "changed": False, "registration_path": str(path)}
    from .installer import write_agent_config

    write_agent_config(path, json.dumps(registration, ensure_ascii=False, indent=2) + "\n")
    return {"status": "ok", "changed": True, "registration_path": str(path)}


def control_host(
    action: str, registration: dict[str, Any], confirmation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    target = inspect_registration(registration)
    home, team = Path(target["home"]), Path(target["team_home"])
    source = Path(registration["source_root"]).resolve()
    if source != distribution_root() or Path(registration["python"]).resolve() != Path(sys.executable).resolve():
        raise ValueError("broker_host_runtime_mismatch")
    for name in ("SHARED_CONTEXT_BROKER_URL", "SHARED_CONTEXT_BROKER_TOKEN"):
        os.environ.pop(name, None)
    os.environ["SHARED_CONTEXT_HOME"] = str(home)
    os.environ["SHARED_CONTEXT_TEAM_HOME"] = str(team)
    os.environ["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"] = "0"
    os.environ["SHARED_CONTEXT_ENV_FILE"] = str(source / ".env")
    os.environ["SHARED_CONTEXT_TEAM_ENV_FILE"] = str(source / "shared-context.team.env")
    from .service_manager import service_status, start_service, stop_service

    if action in {"list-endpoints", "revoke-endpoint"}:
        from .central.broker import TeamBroker
        from .central.work_intent import CentralWorkHandoffs
        from .contracts.governance import EndpointCredentialRegistry, GovernedScopeDirectory

        paths = ContextPaths(home, team)
        creds = EndpointCredentialRegistry(paths)
        broker = TeamBroker(team)
        handoffs = CentralWorkHandoffs(team / "work-intents/handoffs.db", GovernedScopeDirectory(paths))
        if action == "list-endpoints":
            owner_map = {item["endpoint_id"]: item for item in broker.list_owner_endpoints()}
            items = []
            for ep in creds.list_endpoints():
                owner = owner_map.get(ep["endpoint_id"], {})
                profile = (
                    handoffs.member_profile(ep["team_id"], ep["user_id"])
                    if ep["team_id"] and ep["user_id"]
                    else {}
                )
                items.append(
                    {
                        **ep,
                        "url": owner.get("url", ""),
                        "online_status": owner.get("status", "unknown"),
                        "last_seen_at": owner.get("updated_at") or ep.get("updated_at", ""),
                        "display_name": str(profile.get("display_name") or ""),
                        "job_title": str(profile.get("job_title") or ""),
                    }
                )
            return {"status": "ok", "count": len(items), "endpoints": items}
        target_id = str((confirmation or {}).get("endpoint_id") or "").strip()
        if not target_id:
            raise ValueError("broker_host_endpoint_id_required")
        reason = str((confirmation or {}).get("reason") or "admin_revoked").strip()
        revoked = creds.revoke_endpoint(target_id, reason=reason)
        owner_revoked = broker.revoke_owner_endpoint(target_id)
        return {**revoked, "owner_endpoint_revoked": owner_revoked}
    if action in {"cleanup-preview", "cleanup"}:
        from .maintenance import cleanup_plan, execute_cleanup

        paths = ContextPaths(home, team)
        if action == "cleanup-preview":
            return cleanup_plan(paths, "central")
        confirmation = confirmation or {}
        return execute_cleanup(
            paths, "central", expected_digest=confirmation.get("plan_digest", ""),
            confirmed=confirmation.get("confirmed") is True,
        )
    if action == "start":
        from .central.public_project_work import assert_public_project_work_control_schema

        assert_public_project_work_control_schema(ContextPaths(home, team))
        config = json.loads((home / "config.json").read_text(encoding="utf-8-sig"))
        result = start_service(
            "broker", home=home, team_home=team, host=target["host"],
            port=target["port"], token=str(config.get("central", {}).get("token", "")),
        )
        if result["status"] == "restart_required":
            result = stop_service("broker", home=home, team_home=team)
            if result["status"] == "stopped":
                result = start_service(
                    "broker", home=home, team_home=team, host=target["host"],
                    port=target["port"], token=str(config.get("central", {}).get("token", "")),
                )
    elif action == "stop":
        result = stop_service("broker", home=home, team_home=team)
    elif action == "status":
        result = service_status("broker", home=home, team_home=team)
    else:
        raise ValueError("broker_host_action_invalid")
    record = result.get("record", {})
    return {
        "status": result["status"], "reason": result.get("reason", ""),
        "pid": result.get("pid"), "is_host": True, **target,
        "host": record.get("host", target["host"]),
        "port": record.get("port", result.get("port", target["port"])),
    }


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=[
            "register",
            "status",
            "start",
            "stop",
            "cleanup-preview",
            "cleanup",
            "list-endpoints",
            "revoke-endpoint",
        ],
    )
    parser.add_argument("--home", type=Path)
    parser.add_argument("--team-home", type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--bind-host", default="0.0.0.0")
    parser.add_argument("--registration", type=Path)
    parser.add_argument("--endpoint-id", default="")
    parser.add_argument("--reason", default="admin_revoked")
    args = parser.parse_args(arguments)
    try:
        if args.action == "register":
            if args.home is None:
                raise ValueError("broker_host_home_required")
            result = register_host(args.home, args.team_home, args.root, args.bind_host)
        else:
            path = args.registration or manager_root() / "broker-host.json"
            registration = json.loads(path.read_text(encoding="utf-8"))
            if args.action == "cleanup":
                confirmation = json.loads(sys.stdin.read(8193))
            elif args.action == "revoke-endpoint":
                confirmation = {"endpoint_id": args.endpoint_id, "reason": args.reason}
            else:
                confirmation = None
            result = control_host(args.action, registration, confirmation)
    except Exception as error:
        reason = str(error)
        result = {
            "status": "failed",
            "reason": reason if reason.startswith(("broker_host_", "public_project_work_control_", "cleanup_"))
            else "broker_host_operation_failed",
        }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"ok", "running", "already_running", "started", "stopped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
