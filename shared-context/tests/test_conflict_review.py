from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from helpers import start_broker, stop_server, write_runtime_config
from shared_context import cli
from shared_context.central.conflict_presence import CentralConflictPresenceService
from shared_context.contracts.conflict_review import (
    CONFLICT_REVIEW_NOTIFICATION_EVENT,
    INTERNAL_CONFLICT_REVIEW_ENV,
    INTERNAL_CONFLICT_REVIEW_MARKER,
    build_conflict_ai_review_prompt,
    classify_unity_meta_diff,
    normalize_git_origin_url,
    recommended_exchange_mode,
    repo_key_from_git_origin,
)
from shared_context.contracts.governance import AuthenticatedPrincipal, GovernedScopeDirectory
from shared_context.contracts.paths import ContextPaths
from shared_context.mcp.server import validate_mcp_tool_arguments
from shared_context.mcp.tools_v2 import build_v2_tools
from shared_context.plugin import agent_launcher
from shared_context.plugin.git_wip_scanner import (
    build_bundled_git_diff_patch,
    check_remote_drift,
    discover_git_repo_info,
    discover_nested_git_repos,
    probe_patch_merge_conflicts,
    scan_git_wip,
)
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(
    path: Path,
    *,
    origin_url: str,
    files: dict[str, str | bytes],
) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Tester")
    _git(path, "config", "user.email", "tester@example.com")
    _git(path, "remote", "add", "origin", origin_url)
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            fp.write_bytes(content)
        else:
            fp.write_text(content, encoding="utf-8", newline="\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial commit")
    return path


def _start_live_sidecar(
    home: Path,
    broker_url: str,
    *,
    user_id: str,
    display_name: str,
    team_id: str = "team-conflict",
) -> tuple[object, LocalSidecar]:
    token = f"tok-{user_id}"
    server = make_sidecar_server("127.0.0.1", 0, home=home, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sidecar_url = f"http://127.0.0.1:{server.server_port}"
    write_runtime_config(home, broker_url, owner_url=sidecar_url, owner_token=token)
    sidecar = LocalSidecar(home)
    sidecar.state.register_identity(user_id, team_id=team_id, display_name=display_name)
    sidecar.refresh_identity_binding()
    identity = sidecar.state.require_identity()
    assert sidecar._register_owner_endpoint(identity)["status"] == "ok"
    sidecar.setup_identity(user_id, display_name=display_name)
    return server, sidecar


def _wait_until(predicate, *, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_repo_url_normalization_and_unity_meta_semantic_filter() -> None:
    u1 = normalize_git_origin_url("git@git.ntes.com:Team/qz_config.git")
    u2 = normalize_git_origin_url("https://alice@git.ntes.com/team/qz_config/")
    u3 = normalize_git_origin_url("ssh://git@git.ntes.com/team/qz_config.git")
    assert u1 == u2 == u3 == "git.ntes.com/team/qz_config"
    assert repo_key_from_git_origin(u1) == repo_key_from_git_origin(u2)

    assert recommended_exchange_mode(["Scripts/Skill.lua", "Scripts/Buff.lua"]) == "patch"
    assert recommended_exchange_mode(["Tables/Item.xlsx"]) == "excel_diff"
    assert recommended_exchange_mode(["Scripts/Skill.lua", "Tables/Item.xlsx"]) == "excel_diff"
    assert recommended_exchange_mode(["Tables/Legacy.xls"]) == "ask_ai"
    assert recommended_exchange_mode(["Assets/Hero.fbx"]) == "ask_ai"

    # Unity .meta noise vs substantive edits
    noise_diff = (
        "diff --git a/Hero.png.meta b/Hero.png.meta\n"
        "--- a/Hero.png.meta\n"
        "+++ b/Hero.png.meta\n"
        "@@ -1,4 +1,4 @@\n"
        "-fileFormatVersion: 2\n"
        "+fileFormatVersion: 2\n"
        "-timeCreated: 1700000001\n"
        "+timeCreated: 1700009999\n"
        "-  serializedVersion: 3\n"
        "+  serializedVersion: 4\n"
    )
    ok_noise, tag_noise = classify_unity_meta_diff(noise_diff)
    assert ok_noise is False
    assert tag_noise == "meta_engine_noise"

    ab_diff = (
        "diff --git a/Hero.png.meta b/Hero.png.meta\n"
        "--- a/Hero.png.meta\n"
        "+++ b/Hero.png.meta\n"
        "@@ -20,2 +20,2 @@\n"
        "-  assetBundleName: \n"
        "+  assetBundleName: ui_hero\n"
    )
    ok_ab, tag_ab = classify_unity_meta_diff(ab_diff)
    assert ok_ab is True
    assert tag_ab == "meta:ab_name"

    importer_diff = (
        "@@ -10,1 +10,1 @@\n"
        "-  maxTextureSize: 2048\n"
        "+  maxTextureSize: 1024\n"
    )
    ok_imp, tag_imp = classify_unity_meta_diff(importer_diff)
    assert ok_imp is True
    assert tag_imp == "meta:importer"

    prompt = build_conflict_ai_review_prompt(
        review_id="crev_0123456789abcdef",
        requester_user_id="gz10001",
        requester_display_name="张三",
        repo_label="qz_config",
        files=["Item.xlsx"],
        goal="核对道具表掉落列",
        has_excel=True,
        peer_count=3,
    )
    assert prompt.startswith(INTERNAL_CONFLICT_REVIEW_MARKER)
    assert "qz_gateway" in prompt
    assert "review_conflicts" in prompt


def test_git_wip_scanner_meta_filtering_staleness_cap_and_merge_probe(tmp_path: Path) -> None:
    origin = "https://git.internal/game/qz_unity.git"
    base_meta = (
        "fileFormatVersion: 2\n"
        "guid: 11112222333344445555666677778888\n"
        "timeCreated: 1700000001\n"
        "TextureImporter:\n"
        "  serializedVersion: 11\n"
        "  maxTextureSize: 2048\n"
        "  assetBundleName: \n"
    )
    base_lua = "\n".join(f"local line_{i} = {i}" for i in range(1, 25)) + "\n"

    repo_a = _init_git_repo(
        tmp_path / "repo_a",
        origin_url=origin,
        files={
            "Assets/Hero.png.meta": base_meta,
            "Assets/Icon.png.meta": base_meta,
            "Scripts/Skill.lua": base_lua,
            "Scripts/OldDebug.lua": "local debug = false\n",
            "Library/Cache.txt": "ignored\n",
        },
    )
    repo_b = _init_git_repo(
        tmp_path / "repo_b",
        origin_url="git@git.internal:game/qz_unity.git",
        files={
            "Assets/Hero.png.meta": base_meta,
            "Assets/Icon.png.meta": base_meta,
            "Scripts/Skill.lua": base_lua,
            "Scripts/OldDebug.lua": "local debug = false\n",
            "Library/Cache.txt": "ignored\n",
        },
    )
    assert discover_git_repo_info(repo_a)["repo_key"] == discover_git_repo_info(repo_b)["repo_key"]

    # 1. Unity noise edit on Hero.png.meta vs real AB Name edit on Icon.png.meta
    (repo_a / "Assets/Hero.png.meta").write_text(
        base_meta.replace("timeCreated: 1700000001", "timeCreated: 1799999999").replace(
            "serializedVersion: 11", "serializedVersion: 12"
        ),
        encoding="utf-8",
        newline="\n",
    )
    (repo_a / "Assets/Icon.png.meta").write_text(
        base_meta.replace("assetBundleName: ", "assetBundleName: ui_icon"),
        encoding="utf-8",
        newline="\n",
    )
    # 2. Stale untouched dirty file (>7 days old)
    old_file = repo_a / "Scripts/OldDebug.lua"
    old_file.write_text("local debug = true\n", encoding="utf-8", newline="\n")
    nine_days_ago = time.time() - 9 * 86400
    os.utime(old_file, (nine_days_ago, nine_days_ago))
    # 3. Ignored Unity Library file
    (repo_a / "Library/Cache.txt").write_text("dirty cache\n", encoding="utf-8", newline="\n")
    # 4. Real Lua edit near top (line 2)
    (repo_a / "Scripts/Skill.lua").write_text(
        base_lua.replace("local line_2 = 2", "local line_2 = 200"),
        encoding="utf-8",
        newline="\n",
    )

    scan = scan_git_wip(
        repo_a,
        agent_touched_paths={"Scripts/Skill.lua": time.time()},
    )
    assert scan["status"] == "ok"
    found_paths = {f["rel_path"]: f for f in scan["files"]}
    assert "Assets/Hero.png.meta" not in found_paths  # Filtered as Unity noise!
    assert "Assets/Icon.png.meta" in found_paths  # Kept as real AB Name edit!
    assert found_paths["Assets/Icon.png.meta"]["meta_tag"] == "meta:ab_name"
    assert "Scripts/OldDebug.lua" not in found_paths  # Dropped as >7d stale!
    assert "Library/Cache.txt" not in found_paths  # Always ignored!
    assert found_paths["Scripts/Skill.lua"]["provenance"] == "agent_touched"
    assert scan["filtered_noise_count"] == 1
    assert scan["dropped_stale_count"] == 1

    # 5. Zero-pollution three-way merge probe:
    # Case A: Peer B edits far-away line 22 -> auto_mergeable!
    (repo_b / "Scripts/Skill.lua").write_text(
        base_lua.replace("local line_22 = 22", "local line_22 = 2200"),
        encoding="utf-8",
        newline="\n",
    )
    bundle_clean = build_bundled_git_diff_patch(repo_b, ["Scripts/Skill.lua"])
    assert bundle_clean["status"] == "ok"
    assert bundle_clean["files_included"] == ["Scripts/Skill.lua"]
    probe_clean = probe_patch_merge_conflicts(
        repo_a,
        peer_head_sha=bundle_clean["head_sha"],
        peer_patch_text=bundle_clean["patch_text"],
        overlap_paths=["Scripts/Skill.lua"],
    )
    assert probe_clean["status"] == "ok"
    assert probe_clean["auto_mergeable_count"] == 1
    assert probe_clean["conflict_file_count"] == 0
    assert probe_clean["files"][0]["merge_status"] == "auto_mergeable"

    # Case B: Peer B edits the EXACT same line 2 -> real text_conflict!
    (repo_b / "Scripts/Skill.lua").write_text(
        base_lua.replace("local line_2 = 2", "local line_2 = 999"),
        encoding="utf-8",
        newline="\n",
    )
    bundle_clash = build_bundled_git_diff_patch(repo_b, ["Scripts/Skill.lua"])
    probe_clash = probe_patch_merge_conflicts(
        repo_a,
        peer_head_sha=bundle_clash["head_sha"],
        peer_patch_text=bundle_clash["patch_text"],
        overlap_paths=["Scripts/Skill.lua"],
    )
    assert probe_clash["conflict_file_count"] == 1
    assert probe_clash["files"][0]["merge_status"] == "text_conflict"
    assert probe_clash["files"][0]["conflict_hunks"] >= 1
    assert any("<<<<<<<" in s for s in probe_clash["files"][0]["conflict_snippets"])
    # Ensure repo_a working tree was NEVER polluted
    assert "local line_2 = 200" in (repo_a / "Scripts/Skill.lua").read_text(encoding="utf-8")


def test_remote_drift_detection_catches_unpulled_commits(tmp_path: Path) -> None:
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    clone_a = _init_git_repo(
        tmp_path / "clone_a",
        origin_url=str(bare),
        files={"Scripts/Combat.lua": "return 1\n"},
    )
    _git(clone_a, "push", "-u", "origin", "main")

    clone_b = tmp_path / "clone_b"
    _git(tmp_path, "clone", str(bare), str(clone_b))
    _git(clone_b, "config", "user.name", "Bob")
    _git(clone_b, "config", "user.email", "bob@example.com")
    (clone_b / "Scripts/Combat.lua").write_text("return 2\n", encoding="utf-8")
    _git(clone_b, "add", "Scripts/Combat.lua")
    _git(clone_b, "commit", "-m", "bob update")
    _git(clone_b, "push", "origin", "main")

    # Fetch remote refs into clone_a without merging
    _git(clone_a, "fetch", "origin")
    drift = check_remote_drift(clone_a, ["Scripts/Combat.lua"])
    assert drift["status"] == "ok"
    assert len(drift["drifted_files"]) == 1
    assert drift["drifted_files"][0]["rel_path"] == "Scripts/Combat.lua"


def test_central_soft_state_expiry_burn_after_read_and_crowd_circuit_breaker(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    paths.ensure()
    scopes = GovernedScopeDirectory(paths)
    online = {f"gz1000{i}" for i in range(1, 9)} | {"gz10099"}
    svc = CentralConflictPresenceService(
        tmp_path / "team" / "conflicts" / "conflict-presence.sqlite3",
        scopes,
        online_user_ids_getter=lambda: set(online),
        hard_purge_hours=72.0,
        offline_retain_hours=24.0,
        review_ttl_days=7,
        payload_ttl_seconds=900.0,
    )

    def _p(uid: str) -> AuthenticatedPrincipal:
        return AuthenticatedPrincipal(
            team_id="team-1",
            user_id=uid,
            endpoint_id=f"ep-{uid}",
        )

    t0 = 1_700_000_000.0
    rk = repo_key_from_git_origin("https://git.internal/game/qz_unity.git")

    # 1. Slot replacement & empty-set immediate DELETE (anti-bloat!)
    r_sync = svc.sync_presence(
        _p("gz10002"),
        {
            "repo_key": rk,
            "repo_name": "qz_unity",
            "workspace_id": "qz_unity",
            "branch": "main",
            "files": [{"rel_path": "Scripts/A.lua", "hotness": "hot", "provenance": "substantive_local"}],
        },
        now_epoch=t0,
    )
    assert r_sync["action"] == "synced"
    assert svc.stats(now_epoch=t0)["presence_slots"] == 1
    assert svc.stats(now_epoch=t0)["presence_files"] == 1

    # Commit/revert -> empty files clears slot immediately
    r_clear = svc.sync_presence(
        _p("gz10002"),
        {"repo_key": rk, "repo_name": "qz_unity", "workspace_id": "qz_unity", "branch": "main", "files": []},
        now_epoch=t0 + 10,
    )
    assert r_clear["action"] == "cleared"
    assert svc.stats(now_epoch=t0 + 10)["presence_slots"] == 0
    assert svc.stats(now_epoch=t0 + 10)["presence_files"] == 0

    # 2. Crowd-noise circuit breaker: 6 non-agent peers have identical auto-dirty .meta,
    # while gz10099 explicitly edited it with an AI agent!
    for idx in range(2, 8):
        svc.sync_presence(
            _p(f"gz1000{idx}"),
            {
                "repo_key": rk,
                "repo_name": "qz_unity",
                "workspace_id": "qz_unity",
                "branch": "main",
                "files": [
                    {
                        "rel_path": "Assets/Hero.png.meta",
                        "hotness": "hot",
                        "provenance": "substantive_local",
                        "diff_hash": "same_reimport_hash_1234",
                    }
                ],
            },
            now_epoch=t0,
        )
    svc.sync_presence(
        _p("gz10099"),
        {
            "repo_key": rk,
            "repo_name": "qz_unity",
            "workspace_id": "qz_unity",
            "branch": "main",
            "files": [
                {
                    "rel_path": "Assets/Hero.png.meta",
                    "hotness": "hot",
                    "provenance": "agent_touched",
                    "diff_hash": "real_ab_name_edit_9999",
                    "meta_tag": "meta:ab_name",
                }
            ],
        },
        now_epoch=t0,
    )
    chk = svc.check_conflicts(
        _p("gz10001"),
        {
            "repos": [
                {
                    "repo_key": rk,
                    "repo_name": "qz_unity",
                    "workspace_id": "qz_unity",
                    "branch": "main",
                    "target_files": ["Assets/Hero.png.meta"],
                }
            ]
        },
        now_epoch=t0 + 5,
    )
    assert chk["status"] == "ok"
    assert chk["has_conflicts"] is True
    assert [p["user_id"] for p in chk["peers"]] == ["gz10099"]
    assert len(chk["suppressed_crowd_files"]) == 1
    assert chk["suppressed_crowd_files"][0]["suppressed_peer_count"] == 6
    assert chk["suppressed_crowd_files"][0]["reason"] == "crowd_auto_dirty_suspect"

    # 3. 72h hard expiry physically deletes expired slots!
    purged = svc.purge_expired(now_epoch=t0 + 73 * 3600)
    assert purged["purged_slots"] == 7
    assert svc.stats(now_epoch=t0 + 73 * 3600)["presence_slots"] == 0
    assert svc.stats(now_epoch=t0 + 73 * 3600)["presence_files"] == 0

    # 4. Ephemeral patch burn-after-read + 7-day review purge
    created = svc.create_review(
        _p("gz10001"),
        {
            "repo_key": rk,
            "repo_name": "qz_unity",
            "workspace_id": "qz_unity",
            "branch": "main",
            "peers": [{"user_id": "gz10002", "files": ["Scripts/A.lua"]}],
        },
        now_epoch=t0,
    )
    rid = created["review_id"]
    svc.respond_review(
        _p("gz10002"),
        {
            "review_id": rid,
            "response_mode": "patch",
            "patch_text": "diff --git a/Scripts/A.lua b/Scripts/A.lua\n+local x = 1\n",
            "files_included": ["Scripts/A.lua"],
        },
        now_epoch=t0 + 2,
    )
    assert svc.stats(now_epoch=t0 + 3)["ephemeral_payloads"] == 1
    first_read = svc.get_review_status(_p("gz10001"), rid, consume_payloads=True, now_epoch=t0 + 4)
    assert "local x = 1" in first_read["peers"][0]["patch_text"]
    assert svc.stats(now_epoch=t0 + 4)["ephemeral_payloads"] == 0  # Burned immediately!

    second_read = svc.get_review_status(_p("gz10001"), rid, consume_payloads=True, now_epoch=t0 + 5)
    assert second_read["peers"][0].get("payload_expired_or_consumed") is True

    # 7 days later: review record physically deleted
    svc.purge_expired(now_epoch=t0 + 8 * 86400)
    assert svc.stats(now_epoch=t0 + 8 * 86400)["conflict_reviews"] == 0


def test_end_to_end_multi_peer_conflict_review_grant_antiloop_and_mcp_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codex_executable", lambda _env=None: str(fake_codex))
    monkeypatch.setattr(agent_launcher, "copy_text_to_clipboard", lambda _text: True)

    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    srv_a = srv_b = srv_c = None

    try:
        srv_a, sidecar_a = _start_live_sidecar(tmp_path / "home-a", broker_url, user_id="gz10001", display_name="张三")
        srv_b, sidecar_b = _start_live_sidecar(tmp_path / "home-b", broker_url, user_id="gz10002", display_name="李四")
        srv_c, sidecar_c = _start_live_sidecar(tmp_path / "home-c", broker_url, user_id="gz10003", display_name="策划小王")

        # Offline member D (no live owner endpoint URL -> offline_unverified)
        home_d = tmp_path / "home-d"
        write_runtime_config(home_d, broker_url)
        sidecar_d = LocalSidecar(home_d)
        sidecar_d.state.register_identity("gz10004", team_id="team-conflict", display_name="离线老赵")
        sidecar_d.refresh_identity_binding()
        assert sidecar_d._register_owner_endpoint(sidecar_d.state.require_identity())["status"] == "ok"

        lua_origin = "https://git.internal/game/qz_luaworkspace.git"
        cfg_origin = "https://git.internal/game/qz_config.git"
        base_lua = "local a = 1\nlocal b = 2\nlocal c = 3\n"
        base_xlsx = b"PK\x03\x04fake-excel-content-v1"

        a_lua = _init_git_repo(tmp_path / "a_lua", origin_url=lua_origin, files={"Skill.lua": base_lua})
        b_lua = _init_git_repo(tmp_path / "b_lua", origin_url=lua_origin, files={"Skill.lua": base_lua})
        d_lua = _init_git_repo(tmp_path / "d_lua", origin_url=lua_origin, files={"Skill.lua": base_lua})
        a_cfg = _init_git_repo(tmp_path / "a_cfg", origin_url=cfg_origin, files={"Item.xlsx": base_xlsx})
        c_cfg = _init_git_repo(tmp_path / "c_cfg", origin_url=cfg_origin, files={"Item.xlsx": base_xlsx})

        for sc, ws_path, ws_id in (
            (sidecar_a, a_lua, "qz_luaworkspace"),
            (sidecar_a, a_cfg, "qz_config"),
            (sidecar_b, b_lua, "qz_luaworkspace"),
            (sidecar_d, d_lua, "qz_luaworkspace"),
            (sidecar_c, c_cfg, "qz_config"),
        ):
            sc.state.enable_workspace(ws_path, workspace_id=ws_id)

        assert sidecar_a.team.ensure_workspace_project(
            workspace_id="qz_luaworkspace", display_name="Lua", aliases=[], repo_fingerprints=[]
        )["status"] == "ok"
        assert sidecar_a.team.ensure_workspace_project(
            workspace_id="qz_config", display_name="Config", aliases=[], repo_fingerprints=[]
        )["status"] == "ok"

        # All four edit overlapping files across the two repos!
        (a_lua / "Skill.lua").write_text("local a = 10\nlocal b = 2\nlocal c = 3\n", encoding="utf-8", newline="\n")
        (b_lua / "Skill.lua").write_text("local a = 99\nlocal b = 2\nlocal c = 3\n", encoding="utf-8", newline="\n")
        (d_lua / "Skill.lua").write_text("local a = 1\nlocal b = 2\nlocal c = 30\n", encoding="utf-8", newline="\n")
        (a_cfg / "Item.xlsx").write_bytes(b"PK\x03\x04alice-excel-v2")
        (c_cfg / "Item.xlsx").write_bytes(b"PK\x03\x04carol-excel-v2")

        assert sidecar_b.sync_conflict_presence(force=True)["synced"] == 1
        assert sidecar_c.sync_conflict_presence(force=True)["synced"] == 1
        assert sidecar_d.sync_conflict_presence(force=True)["synced"] == 1
        # Simulate Dave shutting down his PC (endpoint goes offline after syncing WIP)
        d_ident = sidecar_d.state.require_identity()
        assert sidecar_d.team.register_owner_endpoint(
            d_ident.local_device_id,
            d_ident.user_id,
            d_ident.team_id,
            status="offline",
            url=sidecar_d.owner_endpoint_url,
            token=sidecar_d.owner_endpoint_token,
        )["status"] == "ok"

        # 1. Multi-repo file-level check from Alice sees Bob (online), Carol (Excel/ask_ai), Dave (offline)!
        chk = sidecar_a.check_conflicts(str(a_lua), include_related_repos=True)
        assert chk["status"] == "ok"
        assert chk["has_conflicts"] is True
        peers_by_id = {p["user_id"]: p for p in chk["peers"]}
        assert set(peers_by_id) == {"gz10002", "gz10003", "gz10004"}
        assert peers_by_id["gz10002"]["recommended_mode"] == "patch"
        assert peers_by_id["gz10003"]["recommended_mode"] == "excel_diff"
        assert peers_by_id["gz10004"]["offline_retained"] is True

        # 2. Alice launches multi-peer review with short wait=0 (async non-blocking)
        rev = sidecar_a.review_conflicts(
            str(a_lua),
            goal="重构技能冷却逻辑并更新道具配置",
            wait_seconds=0.0,
            include_related_repos=True,
        )
        assert rev["status"] == "ok"
        assert len(rev["review_ids"]) == 2  # One for qz_luaworkspace, one for qz_config
        reviews_by_repo = {r["repo_name"]: r for r in rev["reviews"]}
        lua_rid = reviews_by_repo["a_lua"]["review_id"]
        cfg_rid = reviews_by_repo["a_cfg"]["review_id"]

        # Dave (offline) immediately marked offline_unverified without hanging!
        lua_peers_init = {p["user_id"]: p for p in reviews_by_repo["a_lua"]["peers"]}
        assert lua_peers_init["gz10004"]["status"] == "offline_unverified"
        assert lua_peers_init["gz10002"]["status"] == "pending"

        # 3. Bob receives live push notification -> approves with bundled patch + 2h short grant!
        assert _wait_until(
            lambda: any(
                (i.get("notification") or {}).get("review_id") == lua_rid
                for i in sidecar_b.pending_collaboration_notifications().get("items", [])
            )
        )
        b_resp = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "conflict_respond",
                "event_key": f"conflict:{lua_rid}",
                "review_id": lua_rid,
                "response_mode": "patch",
                "remember_grant": True,
            }
        )
        assert b_resp["status"] == "ok"

        # 4. Carol receives Excel conflict review -> dry-run launches local AI (preserving MCP for qz_gateway
        # and injecting INTERNAL_CONFLICT_REVIEW_ENV=1) and submits AI summary via callback!
        assert _wait_until(
            lambda: any(
                (i.get("notification") or {}).get("review_id") == cfg_rid
                for i in sidecar_c.pending_collaboration_notifications().get("items", [])
            )
        )
        c_launch = sidecar_c.handle_collaboration_popup_action(
            {
                "action": "conflict_respond",
                "event_key": f"conflict:{cfg_rid}",
                "review_id": cfg_rid,
                "response_mode": "ai_summary",
            },
            dry_run=True,
        )
        assert c_launch["status"] == "ok"
        launch_id = c_launch["launch"]["launch_id"]
        runner_script_path = Path(c_launch["launch"]["result_file"]).with_name(f"{launch_id}.ps1")
        if runner_script_path.is_file():
            script_body = runner_script_path.read_text(encoding="utf-8-sig")
            assert INTERNAL_CONFLICT_REVIEW_ENV in script_body
            assert "mcp_servers={}" not in script_body  # Preserves qz_gateway Excel MCP!

        # Simulate Carol's agent callback finishing with Excel summary from qz_gateway MCP
        cb = sidecar_c.handle_collaboration_launch_finished(
            {
                "launch_id": c_launch["launch"]["launch_id"],
                "handoff_id": cfg_rid,
                "thread_id": cfg_rid,
                "agent": "codex",
                "mode": "quick_query",
                "workspace_path": str(c_cfg),
                "auto_reply_on_exit": True,
                "reply_text": "通过 qz_gateway 查验：Item.xlsx 的 Sheet1 调整了 ID 1001~1020 的掉落概率，未改表头。",
            },
            spawn_ui=False,
        )
        assert cb["reply_status"] == "conflict_ai_replied"

        # 5. Alice polls status -> gets local git merge-file text_conflict for Bob + AI summary for Carol!
        lua_status = sidecar_a.get_conflict_review_status(lua_rid)
        assert lua_status["review_status"] == "completed"
        bob_peer = next(p for p in lua_status["peers"] if p["user_id"] == "gz10002")
        assert bob_peer["status"] == "responded"
        assert bob_peer["merge_probe"]["conflict_file_count"] == 1
        assert bob_peer["merge_probe"]["files"][0]["merge_status"] == "text_conflict"

        cfg_status = sidecar_a.get_conflict_review_status(cfg_rid)
        assert cfg_status["review_status"] == "completed"
        carol_peer = next(p for p in cfg_status["peers"] if p["user_id"] == "gz10003")
        assert "qz_gateway" in carol_peer["summary_text"]

        # 6. Second review by Alice on Skill.lua -> Bob's 2h short grant auto-responds with ZERO popup!
        rev2 = sidecar_a.review_conflicts(
            str(a_lua),
            peers=["gz10002"],
            wait_seconds=3.0,
            include_related_repos=False,
        )
        assert rev2["status"] == "ok"
        assert rev2["review_status"] == "completed"
        assert rev2["peers"][0]["status"] == "responded"
        assert rev2["peers"][0]["merge_probe"]["conflict_file_count"] == 1

        # 7. Anti-loop guard blocks re-entrant review_conflicts inside internal conflict review!
        monkeypatch.setenv(INTERNAL_CONFLICT_REVIEW_ENV, "1")
        blocked = sidecar_a.review_conflicts(str(a_lua), wait_seconds=0.0)
        assert blocked["status"] == "blocked"
        assert blocked["reason"] == "internal_conflict_review_reentry_blocked"
        monkeypatch.delenv(INTERNAL_CONFLICT_REVIEW_ENV, raising=False)

        # 8. max_auto_peers guardrail prevents accidental mass-spam when > max peers collide
        monkeypatch.setenv("SHARED_CONTEXT_CONFLICT_MAX_AUTO_PEERS", "2")
        guarded = sidecar_a.review_conflicts(
            str(a_lua),
            wait_seconds=0.0,
            include_related_repos=True,
            trigger_source="ai",
        )
        assert guarded["status"] == "needs_peer_selection"
        assert guarded["reason"] == "exceeds_max_auto_peers"
        monkeypatch.delenv("SHARED_CONTEXT_CONFLICT_MAX_AUTO_PEERS", raising=False)

        # 9. MCP v2 tool & CLI dispatch check
        validate_mcp_tool_arguments(
            "review_conflicts",
            {"action": "check", "workspace_path": str(a_lua), "include_related_repos": True},
        )
        v2_registry, _, _, _ = build_v2_tools(lambda: sidecar_a)
        mcp_chk = v2_registry["review_conflicts"](action="check", workspace_path=str(a_lua))
        assert mcp_chk["status"] == "ok"
        assert mcp_chk["has_conflicts"] is True

        parser = cli.build_parser()
        parsed = parser.parse_args(["conflict", "check", "--workspace-path", str(a_lua)])
        cli_res = cli.dispatch(parsed, sidecar_a)
        assert cli_res["status"] == "ok"
        assert cli_res["has_conflicts"] is True

        # 10. Once Bob commits his change and syncs, his conflict disappears cleanly!
        _git(b_lua, "add", "Skill.lua")
        _git(b_lua, "commit", "-m", "bob finished")
        sync_after = sidecar_b.sync_conflict_presence(force=True)
        assert sync_after["repos"][0]["action"] == "cleared"
        chk_after = sidecar_a.check_conflicts(str(a_lua), include_related_repos=False)
        assert "gz10002" not in {p["user_id"] for p in chk_after["peers"]}
    finally:
        for srv in (srv_a, srv_b, srv_c, broker):
            if srv is not None:
                stop_server(srv)


def test_nested_unity_git_repos_qz_registry_and_sibling_qz_config_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    proj_root = tmp_path / "project"
    lua_repo = _init_git_repo(
        proj_root / "qz_luaworkspace",
        origin_url="https://git.internal/game/qz_luaworkspace.git",
        files={"Skill.lua": "return 1\n"},
    )
    cfg_repo = _init_git_repo(
        proj_root / "qz_config",
        origin_url="https://git.internal/game/qz_config.git",
        files={"config/Item.xlsx": b"PK\x03\x04v1"},
    )
    unity_proj = proj_root / "qz_unity" / "qz_unity_chengxu"
    game_repo = _init_git_repo(
        unity_proj / "Assets" / "Game",
        origin_url="https://git.internal/game/Game.git",
        files={"Main.cs": "class Main {}\n"},
    )
    editors_repo = _init_git_repo(
        unity_proj / "Assets" / "Editors",
        origin_url="https://git.internal/game/Editors.git",
        files={"Tool.cs": "class Tool {}\n"},
    )
    res_ui_repo = _init_git_repo(
        unity_proj / "Assets" / "Res_UI",
        origin_url="https://git.internal/game/Res_UI.git",
        files={"Bag.prefab": "yaml\n"},
    )
    # Build-output git repo inside Res_AB should be skipped by nested discovery.
    _init_git_repo(
        unity_proj / "Res_AB" / "StandaloneWindows64",
        origin_url="https://git.internal/game/Res_AB.git",
        files={"ab.bin": b"\x00\x01"},
    )

    nested = discover_nested_git_repos(unity_proj, max_depth=2)
    nested_names = {p.name for p in nested}
    assert nested_names == {"Game", "Editors", "Res_UI"}

    # Write a mock QZ McpServices registry.json pointing at unity_proj
    reg_file = tmp_path / "qz_registry.json"
    reg_file.write_text(
        json.dumps({"projects": {"qz-1": {"project_path": str(unity_proj)}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("SHARED_CONTEXT_QZ_REGISTRY_PATH", str(reg_file))

    home = tmp_path / "home"
    sidecar = LocalSidecar(home)
    sidecar.state.enable_workspace(lua_repo, workspace_id="qz_luaworkspace")

    discovered = sidecar.list_conflict_repos()
    by_name = {r["repo_name"]: r for r in discovered["repos"]}
    assert {"qz_luaworkspace", "qz_config", "Game", "Editors", "Res_UI"} <= set(by_name)
    # Every companion repo inherits the primary enabled workspace_id so it appears under the same Web project!
    for name in ("qz_luaworkspace", "qz_config", "Game", "Editors", "Res_UI"):
        assert by_name[name]["workspace_id"] == "qz_luaworkspace"

    # Custom scan root add/remove via CLI
    extra_repo = _init_git_repo(
        tmp_path / "extra_tools",
        origin_url="https://git.internal/game/extra_tools.git",
        files={"run.py": "print(1)\n"},
    )
    parser = cli.build_parser()
    add_res = cli.dispatch(parser.parse_args(["conflict", "roots", "add", str(extra_repo)]), sidecar)
    assert add_res["status"] == "ok" and add_res["discovered_count"] == 1
    list_res = cli.dispatch(parser.parse_args(["conflict", "roots", "list"]), sidecar)
    assert "extra_tools" in {r["repo_name"] for r in list_res["repos"]}
    rm_res = cli.dispatch(parser.parse_args(["conflict", "roots", "remove", str(extra_repo)]), sidecar)
    assert rm_res["status"] == "ok" and rm_res["removed"] is True
    assert "extra_tools" not in {r["repo_name"] for r in sidecar.list_conflict_repos()["repos"]}
    del cfg_repo, game_repo, editors_repo, res_ui_repo


def test_explicit_target_files_prefilter_owning_git_repo_and_avoid_double_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from shared_context.plugin import conflict_coordinator as cc_mod

    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    srv_a = srv_b = None
    try:
        srv_a, alice = _start_live_sidecar(
            tmp_path / "alice_home", broker_url, user_id="gz20001", display_name="Alice", team_id="team-perf"
        )
        srv_b, bob = _start_live_sidecar(
            tmp_path / "bob_home", broker_url, user_id="gz20002", display_name="Bob", team_id="team-perf"
        )

        a_root = tmp_path / "alice_proj"
        b_root = tmp_path / "bob_proj"
        lua_url = "https://git.internal/game/qz_luaworkspace.git"
        cfg_url = "https://git.internal/game/qz_config.git"
        game_url = "https://git.internal/game/Game.git"
        editors_url = "https://git.internal/game/Editors.git"
        ui_url = "https://git.internal/game/Res_UI.git"

        a_lua = _init_git_repo(a_root / "qz_luaworkspace", origin_url=lua_url, files={"Skill.lua": "return 1\n"})
        a_cfg = _init_git_repo(a_root / "qz_config", origin_url=cfg_url, files={"config/Item.xlsx": b"PK\x03\x04v1"})
        a_unity = a_root / "qz_unity" / "qz_unity_chengxu"
        a_game = _init_git_repo(a_unity / "Assets" / "Game", origin_url=game_url, files={"Scripts/Battle.cs": "class B {}\n"})
        _init_git_repo(a_unity / "Assets" / "Editors", origin_url=editors_url, files={"Tool.cs": "class T {}\n"})
        _init_git_repo(a_unity / "Assets" / "Res_UI", origin_url=ui_url, files={"Hud.prefab": "yaml\n"})

        b_cfg = _init_git_repo(b_root / "qz_config", origin_url=cfg_url, files={"config/Item.xlsx": b"PK\x03\x04v1"})
        b_game = _init_git_repo(b_root / "Game", origin_url=game_url, files={"Scripts/Battle.cs": "class B {}\n"})

        # Register Bob's dirty WIP in qz_config and Assets/Game
        (b_cfg / "config" / "Item.xlsx").write_bytes(b"PK\x03\x04bob-edit")
        (b_game / "Scripts" / "Battle.cs").write_text("class B { int x = 2; }\n", encoding="utf-8")
        bob.state.enable_workspace(b_cfg, workspace_id="qz_luaworkspace")
        bob.state.enable_workspace(b_game, workspace_id="qz_game")
        assert bob.team.ensure_workspace_project(
            workspace_id="qz_luaworkspace", display_name="Project 119", aliases=[], repo_fingerprints=[]
        )["status"] == "ok"
        assert bob.team.ensure_workspace_project(
            workspace_id="qz_game", display_name="Game", aliases=[], repo_fingerprints=[]
        )["status"] == "ok"
        assert bob.sync_conflict_presence(force=True)["synced"] == 2

        # Register Alice's QZ Unity registry + main workspace (5 discovered repos total)
        reg_file = tmp_path / "alice_qz_registry.json"
        reg_file.write_text(
            json.dumps({"projects": {"qz-1": {"project_path": str(a_unity)}}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("SHARED_CONTEXT_QZ_REGISTRY_PATH", str(reg_file))
        alice.state.enable_workspace(a_lua, workspace_id="qz_luaworkspace")
        assert len(alice.list_conflict_repos()["repos"]) == 5

        # Spy on scan_git_wip calls inside conflict_coordinator
        scanned_repos: list[str] = []
        orig_scan = cc_mod.scan_git_wip

        def spy_scan(repo_root: Path, *args: object, **kwargs: object) -> dict[str, object]:
            scanned_repos.append(Path(repo_root).name)
            return orig_scan(repo_root, *args, **kwargs)

        monkeypatch.setattr(cc_mod, "scan_git_wip", spy_scan)

        # 1. Explicit absolute file in qz_config -> ONLY scans qz_config (1 repo, not 5, not 10!)
        scanned_repos.clear()
        res_cfg = alice.check_conflicts(
            str(a_lua),
            target_files=[str(a_cfg / "config" / "Item.xlsx")],
            include_related_repos=True,
        )
        assert res_cfg["status"] == "ok"
        assert res_cfg["has_conflicts"] is True
        assert scanned_repos == ["qz_config"]
        assert [r["repo_name"] for r in res_cfg["scanned_repos"]] == ["qz_config"]
        assert {p["user_id"] for p in res_cfg["peers"]} == {"gz20002"}

        # 2. Explicit relative file from Unity container root -> ONLY scans Assets/Game!
        scanned_repos.clear()
        res_game = alice.check_conflicts(
            str(a_unity),
            target_files=["Assets/Game/Scripts/Battle.cs"],
            include_related_repos=True,
        )
        assert res_game["status"] == "ok"
        assert res_game["has_conflicts"] is True
        assert scanned_repos == ["Game"]
        assert [r["repo_name"] for r in res_game["scanned_repos"]] == ["Game"]
        assert {p["user_id"] for p in res_game["peers"]} == {"gz20002"}

        # 3. Full check without target_files -> scans each of the 5 repos AT MOST ONCE (no double-scan!)
        (a_game / "Scripts" / "Battle.cs").write_text("class B { int y = 9; }\n", encoding="utf-8")
        scanned_repos.clear()
        res_all = alice.check_conflicts(str(a_lua), include_related_repos=True)
        assert res_all["status"] == "ok"
        assert res_all["has_conflicts"] is True
        assert len(scanned_repos) == 5
        assert len(set(scanned_repos)) == 5
    finally:
        for srv in (srv_a, srv_b, broker):
            if srv is not None:
                stop_server(srv)


def test_broker_conflict_check_supports_more_than_16_repos_and_has_repo_index(
    tmp_path: Path,
) -> None:
    import sqlite3

    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    paths.ensure()
    scopes = GovernedScopeDirectory(paths)
    service = CentralConflictPresenceService(
        tmp_path / "team" / "conflicts" / "conflict-presence.sqlite3",
        scopes,
        online_user_ids_getter=lambda: {"gz30001", "gz30002"},
    )
    bob = AuthenticatedPrincipal(user_id="gz30002", team_id="team-perf", endpoint_id="ep-bob")
    alice = AuthenticatedPrincipal(user_id="gz30001", team_id="team-perf", endpoint_id="ep-alice")

    # Verify composite index on presence_slots(team_id, repo_key, expires_at_epoch) exists.
    with sqlite3.connect(service.db_path) as conn:
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
    assert "idx_presence_slots_repo" in indexes
    assert "idx_presence_files_lookup" in indexes

    # Sync Bob's WIP on repo #18 and send an 18-repo query from Alice.
    service.sync_presence(
        bob,
        {
            "repo_key": "gitrepo_repo_18",
            "repo_name": "Repo18",
            "workspace_id": "ws18",
            "branch": "main",
            "head_sha": "abc",
            "files": [{"rel_path": "src/target.cs", "change_kind": "modified", "hotness": "hot"}],
        },
    )
    repos_payload = [
        {
            "repo_key": f"gitrepo_repo_{i:02d}",
            "repo_name": f"Repo{i:02d}",
            "workspace_id": f"ws{i:02d}",
            "branch": "main",
            "target_files": ["src/target.cs"],
        }
        for i in range(1, 19)
    ]
    res = service.check_conflicts(alice, {"repos": repos_payload})
    assert res["status"] == "ok"
    assert res["has_conflicts"] is True
    assert [r["repo_key"] for r in res["repos"]] == ["gitrepo_repo_18"]


def test_orphan_meta_guid_empty_folder_and_web_crowd_noise_folding(
    tmp_path: Path,
) -> None:
    from shared_context.contracts.conflict_review import is_empty_folder_unity_meta

    guid_only_diff = (
        "diff --git a/fx.tif.meta b/fx.tif.meta\n"
        "@@ -1,3 +1,3 @@\n"
        " fileFormatVersion: 2\n"
        "-guid: f3d086632a6674942ad2858b464bc60f\n"
        "+guid: dd69b0b31881aed46a44f97f7a898d74\n"
    )
    ok_orphan, tag_orphan = classify_unity_meta_diff(guid_only_diff, companion_asset_changed=False)
    assert ok_orphan is False and tag_orphan == "meta_guid_only_noise"
    ok_paired, tag_paired = classify_unity_meta_diff(guid_only_diff, companion_asset_changed=True)
    assert ok_paired is True and tag_paired == "meta:guid"

    guid_plus_ab_diff = guid_only_diff + "-  assetBundleName: \n+  assetBundleName: fx_pack\n"
    ok_ab, tag_ab = classify_unity_meta_diff(guid_plus_ab_diff, companion_asset_changed=False)
    assert ok_ab is True and tag_ab == "meta:ab_name"

    empty_folder_meta = (
        "fileFormatVersion: 2\n"
        "guid: c977042f234f96346b1c6723f4326a5b\n"
        "folderAsset: yes\n"
        "DefaultImporter:\n"
        "  externalObjects: {}\n"
        "  userData: \n"
        "  assetBundleName: \n"
        "  assetBundleVariant: \n"
    )
    assert is_empty_folder_unity_meta(empty_folder_meta) is True
    assert is_empty_folder_unity_meta(empty_folder_meta.replace("assetBundleName: ", "assetBundleName: model_pack")) is False

    # End-to-end scan_git_wip: orphan guid-only .tif.meta + empty folder .meta dropped;
    # real asset + real ab_name .meta + paired guid .meta kept!
    repo = _init_git_repo(
        tmp_path / "res_effects",
        origin_url="https://git.internal/game/Res_Effects.git",
        files={
            "fx_orphan.tif": b"\x00\x01",
            "fx_orphan.tif.meta": "fileFormatVersion: 2\nguid: 11111111111111111111111111111111\nTextureImporter:\n  assetBundleName: \n",
            "fx_paired.tif": b"\x00\x02",
            "fx_paired.tif.meta": "fileFormatVersion: 2\nguid: 22222222222222222222222222222222\nTextureImporter:\n  assetBundleName: \n",
            "fx_ab.tif": b"\x00\x03",
            "fx_ab.tif.meta": "fileFormatVersion: 2\nguid: 33333333333333333333333333333333\nTextureImporter:\n  assetBundleName: \n",
        },
    )
    (repo / "fx_orphan.tif.meta").write_text(
        "fileFormatVersion: 2\nguid: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\nTextureImporter:\n  assetBundleName: \n",
        encoding="utf-8",
    )
    (repo / "fx_paired.tif").write_bytes(b"\x00\x99")
    (repo / "fx_paired.tif.meta").write_text(
        "fileFormatVersion: 2\nguid: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\nTextureImporter:\n  assetBundleName: \n",
        encoding="utf-8",
    )
    (repo / "fx_ab.tif.meta").write_text(
        "fileFormatVersion: 2\nguid: 33333333333333333333333333333333\nTextureImporter:\n  assetBundleName: fx_bundle\n",
        encoding="utf-8",
    )
    (repo / "empty_dir").mkdir()
    (repo / "empty_dir.meta").write_text(empty_folder_meta, encoding="utf-8")

    scan = scan_git_wip(repo)
    kept_paths = {f["rel_path"] for f in scan["files"]}
    assert "fx_orphan.tif.meta" not in kept_paths
    assert "empty_dir.meta" not in kept_paths
    assert {"fx_paired.tif", "fx_paired.tif.meta", "fx_ab.tif.meta"} == kept_paths
    assert scan["filtered_noise_count"] == 2

    # Broker Web listing: crowd-dirty prefab (3 users identical hash) + legacy orphan meta:guid
    # are flagged auto_noise_suspect and excluded from red overlap count!
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    paths.ensure()
    scopes = GovernedScopeDirectory(paths)
    svc = CentralConflictPresenceService(
        tmp_path / "team" / "conflicts" / "conflict-presence.sqlite3",
        scopes,
        online_user_ids_getter=lambda: {"gz1", "gz2", "gz3"},
    )
    p1 = AuthenticatedPrincipal(user_id="gz1", team_id="team-x", endpoint_id="ep1")
    p2 = AuthenticatedPrincipal(user_id="gz2", team_id="team-x", endpoint_id="ep2")
    p3 = AuthenticatedPrincipal(user_id="gz3", team_id="team-x", endpoint_id="ep3")

    for p, extra in (
        (
            p1,
            [
                {"rel_path": "Skill.lua", "change_kind": "M", "hotness": "hot", "diff_hash": "h-a"},
                {"rel_path": "legacy.tif.meta", "change_kind": "M", "hotness": "hot", "meta_tag": "meta:guid", "diff_hash": "h-g1"},
            ],
        ),
        (
            p2,
            [{"rel_path": "Skill.lua", "change_kind": "M", "hotness": "hot", "diff_hash": "h-b"}],
        ),
        (p3, []),
    ):
        svc.sync_presence(
            p,
            {
                "repo_key": "gitrepo_fx",
                "repo_name": "Res_Effects",
                "workspace_id": "ws119",
                "branch": "master",
                "head_sha": "abc",
                "files": [
                    {"rel_path": "AutoDirty.prefab", "change_kind": "M", "hotness": "hot", "diff_hash": "same-reimport-hash"},
                    {"rel_path": "RealThreeWay.lua", "change_kind": "M", "hotness": "hot", "diff_hash": f"distinct-{p.user_id}"},
                    *extra,
                ],
            },
        )

    listing = svc.list_project_changed_files(p1, project_id="ws119", workspace_ids=["ws119"])
    assert listing["status"] == "ok"
    assert listing["summary"]["overlap_files"] == 2  # Skill.lua (2-way) + RealThreeWay.lua (3-way distinct diffs)!
    assert listing["summary"]["auto_noise_files"] == 4  # 3x AutoDirty.prefab + 1x legacy.tif.meta
    assert listing["summary"]["substantive_files"] == 5  # 2x Skill.lua + 3x RealThreeWay.lua
    files_by_key = {(f["rel_path"], f["user_id"]): f for f in listing["repos"][0]["files"]}
    assert files_by_key[("AutoDirty.prefab", "gz1")]["auto_noise_suspect"] is True
    assert files_by_key[("AutoDirty.prefab", "gz1")]["auto_noise_reason"] == "crowd_auto_dirty"
    assert files_by_key[("AutoDirty.prefab", "gz1")]["overlap_count"] == 0
    assert files_by_key[("legacy.tif.meta", "gz1")]["auto_noise_suspect"] is True
    assert files_by_key[("legacy.tif.meta", "gz1")]["auto_noise_reason"] == "meta_guid_only"
    assert files_by_key[("Skill.lua", "gz1")]["auto_noise_suspect"] is False
    assert files_by_key[("Skill.lua", "gz1")]["overlap_count"] == 2
    assert files_by_key[("RealThreeWay.lua", "gz1")]["auto_noise_suspect"] is False
    assert files_by_key[("RealThreeWay.lua", "gz1")]["overlap_count"] == 3
