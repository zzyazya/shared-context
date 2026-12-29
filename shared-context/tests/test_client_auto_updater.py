from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
import zipfile

from helpers import start_broker, stop_server
from shared_context.central.release_feed import RELEASE_FEED_SCHEMA
from shared_context.plugin.client_auto_updater import (
    check_and_apply_client_auto_update,
)


def _make_client_zip(dest: Path, *, release_id: str, build_number: int) -> tuple[str, int]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("shared-context-client.exe", b"MZ-FAKE-CLIENT-BINARY")
        zf.writestr(
            "client-release.json",
            json.dumps(
                {
                    "schema": "shared_context_member_release.v1",
                    "version": "1.0.0",
                    "build_number": build_number,
                    "release_id": release_id,
                    "executable": "shared-context-client.exe",
                },
                ensure_ascii=False,
            ),
        )
    raw = dest.read_bytes()
    return hashlib.sha256(raw).hexdigest(), len(raw)


def test_client_auto_updater_downloads_verifies_swaps_and_guards_loops(tmp_path: Path) -> None:
    team_home = tmp_path / "team"
    releases_dir = team_home / "releases"
    zip_name = "shared-context-client-b9-win-x64.zip"
    sha, size = _make_client_zip(
        releases_dir / zip_name,
        release_id="rel_build_9",
        build_number=9,
    )
    (releases_dir / "latest.json").write_text(
        json.dumps(
            {
                "schema": RELEASE_FEED_SCHEMA,
                "version": "1.0.0",
                "build_number": 9,
                "published_at": "2026-12-29T06:00:00Z",
                "notes": "Auto update test build",
                "platform": "win-x64",
                "artifacts": {
                    "client": {
                        "filename": zip_name,
                        "sha256": sha,
                        "size_bytes": size,
                        "release_id": "rel_build_9",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    server = start_broker(team_home, token="broker-token")
    try:
        home = tmp_path / "home"
        home.mkdir()
        (home / "config.json").write_text(
            json.dumps(
                {
                    "central": {
                        "enabled": True,
                        "url": f"http://127.0.0.1:{server.server_port}",
                        "token": "broker-token",
                    }
                }
            ),
            encoding="utf-8",
        )
        mcp_root = tmp_path / "mcp_root"
        mcp_root.mkdir()

        # Seed an older active client (Build #8)
        old_dir = mcp_root / "client-releases" / "b8-00000000"
        old_dir.mkdir(parents=True)
        (old_dir / "shared-context-client.exe").write_bytes(b"OLD")
        (old_dir / "client-release.json").write_text(
            json.dumps({"release_id": "rel_build_8", "build_number": 8}),
            encoding="utf-8",
        )
        (mcp_root / "shared-context-active.json").write_text(
            json.dumps(
                {
                    "executable": str(old_dir / "shared-context-client.exe"),
                    "release_id": "rel_build_8",
                    "build_number": 8,
                    "feed_build_number": 8,
                }
            ),
            encoding="utf-8",
        )

        # 1. Opt-out preference disables auto-update
        (mcp_root / "desktop-workbench.json").write_text(
            json.dumps({"auto_update": False}), encoding="utf-8"
        )
        res_off = check_and_apply_client_auto_update(
            home=home, team_home=team_home, mcp_root=mcp_root, force_allow_non_frozen=True
        )
        assert res_off == {"status": "skipped", "reason": "auto_update_disabled"}

        # 2. Re-enable; cross-process hot-update.lock prevents racing with Workbench
        (mcp_root / "desktop-workbench.json").write_text(
            json.dumps({"auto_update": True}), encoding="utf-8"
        )
        lock_file = mcp_root / "hot-update.lock"
        lock_file.write_text('{"owner":"workbench"}', encoding="utf-8")
        res_locked = check_and_apply_client_auto_update(
            home=home, team_home=team_home, mcp_root=mcp_root, force_allow_non_frozen=True
        )
        assert res_locked["status"] == "already_updating"
        lock_file.unlink()

        # 3. Clean auto-update succeeds: downloads, verifies SHA-256, extracts, swaps active.json, spawns restart
        spawned: list[tuple[Path, Path, Path]] = []
        res_ok = check_and_apply_client_auto_update(
            home=home,
            team_home=team_home,
            mcp_root=mcp_root,
            force_allow_non_frozen=True,
            restart_spawner=lambda exe, h, th: spawned.append((exe, h, th)),
        )
        assert res_ok["status"] == "restarting", res_ok
        assert res_ok["build_number"] == 9
        assert len(spawned) == 1
        new_exe = spawned[0][0]
        assert new_exe.is_file()
        assert new_exe.parent.name == f"b9-{sha[:8]}"
        active_after = json.loads((mcp_root / "shared-context-active.json").read_text(encoding="utf-8"))
        assert active_after["release_id"] == "rel_build_9"
        assert active_after["feed_build_number"] == 9
        assert Path(active_after["executable"]) == new_exe
        assert not (mcp_root / "hot-update.lock").exists()

        # 4. Subsequent check sees up_to_date and clears loop-guard attempts
        res_up = check_and_apply_client_auto_update(
            home=home, team_home=team_home, mcp_root=mcp_root, force_allow_non_frozen=True
        )
        assert res_up == {"status": "up_to_date", "build_number": 9}
        state_after = json.loads((mcp_root / "auto-update-state.json").read_text(encoding="utf-8"))
        assert state_after["client_consecutive_attempts"] == 0

        # 5. Loop-guard circuit breaker stops repeated attempts for the same build key
        (mcp_root / "shared-context-active.json").write_text(
            json.dumps({"executable": str(old_dir / "shared-context-client.exe"), "release_id": "rel_build_8"}),
            encoding="utf-8",
        )
        (mcp_root / "auto-update-state.json").write_text(
            json.dumps(
                {
                    "client_last_attempt_key": f"client:b9:{sha[:12]}",
                    "client_consecutive_attempts": 2,
                    "client_last_attempt_epoch": 9_999_999_999,
                }
            ),
            encoding="utf-8",
        )
        res_guard = check_and_apply_client_auto_update(
            home=home, team_home=team_home, mcp_root=mcp_root, force_allow_non_frozen=True
        )
        assert res_guard["status"] == "skipped_loop_guard"
    finally:
        stop_server(server)
