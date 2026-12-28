from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import threading
from urllib import request
from urllib.error import HTTPError

import pytest

from shared_context.central.http_server import make_broker_server
from shared_context.central.release_feed import CentralReleaseFeed

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish_release as pub  # noqa: E402


def _make_staged_artifacts(base: Path, suffix: str) -> tuple[Path, Path]:
    wb_dir = base / f"wb-{suffix}"
    wb_dir.mkdir(parents=True)
    wb_bytes = f"fake-workbench-binary-{suffix}".encode("utf-8")
    (wb_dir / "shared-context-workbench.exe").write_bytes(wb_bytes)
    (wb_dir / "workbench-release.json").write_text(
        json.dumps({"release_id": f"wb-rel-{suffix}", "version": "1.0.0"}),
        encoding="utf-8",
    )

    cli_dir = base / f"cli-{suffix}"
    cli_dir.mkdir(parents=True)
    (cli_dir / "shared-context-client.exe").write_bytes(f"fake-client-{suffix}".encode("utf-8"))
    (cli_dir / "client-release.json").write_text(
        json.dumps({"release_id": f"cli-rel-{suffix}", "version": "1.0.0"}),
        encoding="utf-8",
    )
    return wb_dir, cli_dir


def test_release_feed_publish_incremental_download_and_security(tmp_path: Path) -> None:
    team_home = tmp_path / "team-broker"
    team_home.mkdir()
    feed = CentralReleaseFeed(team_home)
    assert feed.latest() == {"status": "no_release", "available": False, "release": None}

    wb1, cli1 = _make_staged_artifacts(tmp_path / "stage", "v1")
    res1 = pub.publish_release(
        team_home=team_home,
        broker_state_home=None,
        config_path=tmp_path / "unused.json",
        component="all",
        notes="首次热更发布",
        workbench_dir=wb1,
        client_dir=cli1,
    )
    assert res1["build_number"] == 1
    assert set(res1["artifacts"]) == {"workbench", "client"}

    # Incremental workbench-only publish preserves previous client artifact
    wb2, _ = _make_staged_artifacts(tmp_path / "stage", "v2")
    res2 = pub.publish_release(
        team_home=team_home,
        broker_state_home=None,
        config_path=tmp_path / "unused.json",
        component="workbench",
        notes="仅更新工作台 UI",
        workbench_dir=wb2,
    )
    assert res2["build_number"] == 2
    assert res2["artifacts"]["workbench"]["filename"] == "shared-context-workbench-b2.exe"
    assert res2["artifacts"]["client"]["filename"] == "shared-context-client-b1-win-x64.zip"

    # Serve over real BrokerHTTPServer with Bearer auth
    token = "team-release-token-xyz"
    server = make_broker_server("127.0.0.1", 0, team_home=team_home, token=token)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Unauthenticated request must fail 401
        with pytest.raises(HTTPError) as exc_unauth:
            request.urlopen(f"http://127.0.0.1:{port}/releases/latest", timeout=5)
        assert exc_unauth.value.code == 401

        # Authenticated /releases/latest returns Build #2
        req = request.Request(
            f"http://127.0.0.1:{port}/releases/latest",
            headers={"Authorization": f"Bearer {token}"},
        )
        with request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["status"] == "ok" and data["available"] is True
        assert data["release"]["build_number"] == 2
        assert data["release"]["notes"] == "仅更新工作台 UI"

        # Download workbench artifact and verify SHA-256
        wb_art = data["release"]["artifacts"]["workbench"]
        dl_req = request.Request(
            f"http://127.0.0.1:{port}{wb_art['download_path']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        with request.urlopen(dl_req, timeout=5) as resp:
            payload = resp.read()
        assert hashlib.sha256(payload).hexdigest() == wb_art["sha256"]
        assert payload == b"fake-workbench-binary-v2"

        # Traversal or unlisted filename must be rejected with 400
        for bad in ("latest.json", "..%2Fconfig.json", "shared-context-workbench-b1.exe"):
            bad_req = request.Request(
                f"http://127.0.0.1:{port}/releases/download/{bad}",
                headers={"Authorization": f"Bearer {token}"},
            )
            with pytest.raises(HTTPError) as exc_bad:
                request.urlopen(bad_req, timeout=5)
            assert exc_bad.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
