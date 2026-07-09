from __future__ import annotations

import argparse
import json
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..contracts.auth import AuthManager
from ..contracts.http_server import JsonHandler
from ..contracts.paths import ContextPaths
from ..contracts.serde import identity_from_dict, maintenance_job_from_dict, manifest_from_dict, project_from_dict, workspace_from_dict
from ..contracts.utils import to_plain
from .broker import TeamBroker

def make_broker_server(host: str, port: int, team_home: Path | None = None, token: str = "") -> ThreadingHTTPServer:
    broker = TeamBroker(team_home)
    auth_paths = ContextPaths(team_home.parent if team_home else None, team_home)
    if token:
        store = broker.store
        store.write_json(auth_paths.root / "auth.json", {"token": token})

    def route_get(path: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/health":
            return {"status": "ok", "service": "shared-context-broker", "team_home": str(broker.paths.team_root)}
        return {"status": "not_found", "path": path}

    def route_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/owner-endpoints/register":
            broker.register_owner_endpoint(
                endpoint_id=payload["endpoint_id"],
                owner_user_id=payload["owner_user_id"],
                ctx_home=Path(payload.get("ctx_home") or broker.paths.root),
                status=payload.get("status", "online"),
                url=payload.get("url", ""),
                token=payload.get("token", ""),
            )
            return {"status": "ok", "endpoint_id": payload["endpoint_id"]}
        if path == "/owner-endpoints/status":
            broker.set_owner_endpoint_status(payload["endpoint_id"], payload.get("status", "offline"))
            return {"status": "ok", "endpoint_id": payload["endpoint_id"]}
        if path == "/resources/publish":
            return broker.publish_resource(manifest_from_dict(payload["resource"]), identity_from_dict(payload["actor"]))
        if path == "/resources/revoke":
            return broker.revoke_resource(payload["resource_id"], identity_from_dict(payload["actor"]))
        if path == "/resources/search":
            identity = identity_from_dict(payload["identity"])
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            return broker.search_resources(
                identity,
                workspace,
                query=payload.get("query", ""),
                scope=payload.get("scope", "all"),
                limit=int(payload.get("limit", 10) or 10),
                rerank=payload.get("rerank", "auto"),
            )
        if path == "/resources/get":
            identity = identity_from_dict(payload["identity"])
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            return broker.get_visible_resource(payload["resource_id"], identity, workspace)
        if path == "/resources/search-meta":
            identity = identity_from_dict(payload["identity"])
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            return broker.search_meta(identity, workspace)
        if path == "/projects/upsert":
            return broker.upsert_project(project_from_dict(payload["project"]), identity_from_dict(payload["actor"]))
        if path == "/projects/list":
            return {"status": "ok", "projects": [to_plain(item) for item in broker.list_projects()]}
        if path == "/projects/maintainers/set":
            return broker.set_project_maintainers(
                payload["project_id"],
                payload.get("maintainer_user_ids", []),
                identity_from_dict(payload["actor"]),
                display_name=payload.get("display_name", ""),
                create_if_missing=bool(payload.get("create_if_missing", False)),
            )
        if path == "/projects/official-resources/add":
            return broker.add_project_official_resource(
                payload["project_id"],
                payload["resource_id"],
                identity_from_dict(payload["actor"]),
            )
        if path == "/maintenance/enqueue":
            return broker.enqueue_maintenance_job(
                maintenance_job_from_dict(payload["job"]),
                actor_user_id=payload.get("actor_user_id", ""),
            )
        if path == "/maintenance/run":
            return broker.run_maintenance_jobs(
                limit=int(payload.get("limit", 20) or 20),
                actor_user_id=payload.get("actor_user_id", "central_steward"),
            )
        if path == "/read-through":
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            result = broker.read_through(
                payload["resource_id"],
                identity_from_dict(payload["requester"]),
                load_mode=payload.get("load_mode", "full_text"),
                workspace=workspace,
                nonce=payload.get("nonce", ""),
            )
            return to_plain(result)
        if path == "/read-through-slice":
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            return broker.read_through_slice(
                payload["resource_id"],
                identity_from_dict(payload["requester"]),
                operation=payload.get("operation", "summary"),
                query=payload.get("query", ""),
                start_line=int(payload.get("start_line", 1) or 1),
                line_count=int(payload.get("line_count", 80) or 80),
                max_results=int(payload.get("max_results", 20) or 20),
                workspace=workspace,
                nonce=payload.get("nonce", ""),
            )
        return {"status": "not_found", "path": path}

    server = ThreadingHTTPServer((host, port), JsonHandler)
    server.auth_manager = AuthManager(auth_paths)  # type: ignore[attr-defined]
    server.route_get = route_get  # type: ignore[attr-defined]
    server.route_post = route_post  # type: ignore[attr-defined]
    return server



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shared-context-broker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--team-home", default="")
    parser.add_argument("--token", default="")
    args = parser.parse_args(argv)
    server = make_broker_server(args.host, args.port, Path(args.team_home) if args.team_home else None, args.token)
    print(json.dumps({"status": "serving", "mode": "broker", "host": args.host, "port": args.port}, ensure_ascii=False), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
