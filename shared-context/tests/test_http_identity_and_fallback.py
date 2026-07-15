from __future__ import annotations

import json
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from helpers import (
    issue_test_endpoint_enrollment,
    start_broker,
    stop_server,
    write_runtime_config,
)
from shared_context.contracts.http_client import get_json
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar


def test_user_id_is_normalized_and_validated(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")

    identity = sidecar.state.register_identity("GZ1270")

    assert identity.user_id == "gz1270"
    with pytest.raises(ValueError):
        sidecar.state.register_identity("gz12ab")


def test_http_sidecar_requires_token(tmp_path: Path) -> None:
    server = make_sidecar_server(
        "127.0.0.1",
        0,
        tmp_path / "home",
        tmp_path / "team",
        token="secret",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/health"
    try:
        with pytest.raises(HTTPError) as exc:
            urlopen(Request(url, method="GET"), timeout=5)
        assert exc.value.code == 401
        ok = get_json(url, token="secret")
        assert ok["status"] == "ok"
    finally:
        server.shutdown()
        server.server_close()


def test_service_reconcile_refreshes_owner_endpoint_without_new_publish(
    tmp_path: Path,
) -> None:
    team = tmp_path / "team"
    broker = start_broker(team)
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    owner_home = tmp_path / "owner_home"
    write_runtime_config(
        owner_home,
        broker_url,
        enrollment_credential=issue_test_endpoint_enrollment(
            team,
            owner_home,
            "gz1001",
            "weiguang",
        ),
    )
    try:
        owner = LocalSidecar(owner_home, team)
        identity = owner.state.register_identity("gz1001", team_id="weiguang")

        result = owner.run_context_triggers(
            trigger_name="service_reconcile",
            all_workspaces=True,
        )

        endpoints = json.loads(
            (team / "users" / "owner-endpoints.json").read_text(
                encoding="utf-8"
            )
        )["endpoints"]
    finally:
        stop_server(broker)

    assert result["reason"] == "no_enabled_workspaces"
    assert endpoints[identity.local_device_id]["url"] == "http://127.0.0.1:8765"
