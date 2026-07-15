from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Mapping

from shared_context.central.http_server import make_broker_server
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialRegistry,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import stable_id


class NoArtifactOwnerControl:
    """Strict test dependency for control-plane cases outside Artifact ownership."""

    def apply_owner_operation(
        self,
        principal: AuthenticatedPrincipal,
        operation: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        del principal, operation, payload
        raise AssertionError("artifact owner control must not be invoked")


def make_project(tmp_path: Path, name: str = "project") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / ".git").mkdir()
    (root / "AGENTS.md").write_text(
        "# Project Rules\n\nAlways use Chinese replies.\n\n" + ("filler line\n" * 80) + "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK\n",
        encoding="utf-8",
    )
    (root / ".cursor" / "rules").mkdir(parents=True)
    (root / ".cursor" / "rules" / "global.mdc").write_text(
        "# Cursor Rule\n\nUse structured output.\n",
        encoding="utf-8",
    )
    (root / "docs").mkdir()
    (root / "docs" / "draft.md").write_text("# Draft\n\nThis draft is not a context asset by default.\n", encoding="utf-8")
    return root


def write_git_remote(project: Path, url: str) -> None:
    (project / ".git" / "config").write_text(
        f'[remote "origin"]\n\turl = {url}\n',
        encoding="utf-8",
    )


def make_nested_project(tmp_path: Path) -> tuple[Path, Path]:
    monorepo = tmp_path / "monorepo"
    sub = monorepo / "apps" / "service"
    sub.mkdir(parents=True)
    (monorepo / ".git").mkdir()
    (sub / "AGENTS.md").write_text("# Service Rules\n\nUse service boundary.\n", encoding="utf-8")
    return monorepo, sub


def resource_ids(result: dict) -> list[str]:
    return [item["resource_id"] for item in result.get("resources", [])]


def start_broker(team_home: Path, token: str = "broker-token"):
    server = make_broker_server("127.0.0.1", 0, team_home, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def stop_server(server) -> None:
    server.shutdown()
    server.server_close()


def write_runtime_config(
    home: Path,
    broker_url: str,
    broker_token: str = "broker-token",
    owner_url: str = "",
    owner_token: str = "",
    enrollment_credential: str = "",
) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(
        json.dumps(
            {
                "version": 1,
                "central": {"enabled": True, "url": broker_url, "token": broker_token},
                "owner_endpoint": {
                    "auto_register": True,
                    "url": owner_url,
                    "token": owner_token,
                    "enrollment_credential": enrollment_credential,
                    "host": "127.0.0.1",
                    "port": 8765,
                    "advertise_host": "127.0.0.1",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def issue_test_endpoint_enrollment(
    team_home: Path,
    home: Path,
    user_id: str,
    team_id: str,
    *,
    endpoint_id: str = "",
) -> str:
    exact_endpoint_id = endpoint_id or stable_id(
        "device", user_id.strip().lower() + str(home.resolve())
    )
    issued = EndpointCredentialRegistry(
        ContextPaths(team_home.parent, team_home)
    ).issue_enrollment_credential(
        endpoint_id=exact_endpoint_id,
        user_id=user_id,
        team_id=team_id,
    )
    return str(issued["enrollment_credential"])
