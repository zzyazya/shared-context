from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import time
import zipfile
from pathlib import Path

import pytest

from helpers import call_mcp_tool, start_broker, stop_server, write_runtime_config
from shared_context.contracts.change_bundle import (
    CHANGE_BUNDLE_FILENAME,
    diff_xlsx_bytes,
    parse_xlsx_bytes,
)
from shared_context.contracts.models import LocalPolicies
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.work_intent import (
    COLLABORATION_INBOUND_PREFIX,
    FORBIDDEN_COLLABORATION_CLI_FLAGS,
)
from shared_context.mcp import server as mcp_server
from shared_context.plugin import agent_launcher
from shared_context.plugin.agent_launcher import VisibleAgentLauncher, build_agent_cli_argv
from shared_context.plugin.change_bundle import build_local_change_bundle, extract_change_bundle
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.sidecar import LocalSidecar


def _make_xlsx_bytes(sheets: dict[str, list[list[str]]]) -> bytes:
    """Build a minimal valid .xlsx workbook using only stdlib zipfile + XML."""

    buf = io.BytesIO()
    shared_strings: list[str] = []
    ss_index: dict[str, int] = {}

    def _ss_id(text: str) -> int:
        if text not in ss_index:
            ss_index[text] = len(shared_strings)
            shared_strings.append(text)
        return ss_index[text]

    def _xml_escape(s: str) -> str:
        return (
            s.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    def _col_letter(idx: int) -> str:
        n = idx + 1
        out: list[str] = []
        while n > 0:
            n, rem = divmod(n - 1, 26)
            out.append(chr(ord("A") + rem))
        return "".join(reversed(out))

    wb_sheets_xml: list[str] = []
    rels_xml: list[str] = []
    sheet_files: dict[str, str] = {}

    for idx, (sheet_name, rows) in enumerate(sheets.items(), start=1):
        rid = f"rId{idx}"
        wb_sheets_xml.append(
            f'<sheet name="{_xml_escape(sheet_name)}" sheetId="{idx}" '
            f'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:id="{rid}"/>'
        )
        rels_xml.append(
            f'<Relationship Id="{rid}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        row_xmls: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            cell_xmls: list[str] = []
            for c_idx, val in enumerate(row):
                if val == "":
                    continue
                ref = f"{_col_letter(c_idx)}{r_idx}"
                if val.isdigit():
                    cell_xmls.append(f'<c r="{ref}"><v>{val}</v></c>')
                else:
                    sid = _ss_id(val)
                    cell_xmls.append(f'<c r="{ref}" t="s"><v>{sid}</v></c>')
            if cell_xmls:
                row_xmls.append(f'<row r="{r_idx}">{"".join(cell_xmls)}</row>')
        sheet_files[f"xl/worksheets/sheet{idx}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>'
        )

    ss_items = "".join(f"<si><t>{_xml_escape(s)}</t></si>" for s in shared_strings)
    shared_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"{ss_items}</sst>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheets>{"".join(wb_sheets_xml)}</sheets></workbook>'
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{"".join(rels_xml)}</Relationships>'
    )
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        zf.writestr("xl/sharedStrings.xml", shared_xml)
        for path, content in sheet_files.items():
            zf.writestr(path, content)
    return buf.getvalue()


def _init_git_repo(repo_dir: Path, origin_url: str) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", origin_url], cwd=str(repo_dir), check=True, capture_output=True)


def _git_commit_all(repo_dir: Path, msg: str = "init") -> None:
    subprocess.run(["git", "add", "-A"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(repo_dir), check=True, capture_output=True)


def _start_live_sidecar(
    home: Path,
    broker_url: str,
    *,
    user_id: str,
    display_name: str,
    team_id: str = "team-bundle",
) -> tuple[object, LocalSidecar]:
    token = f"tok-{user_id}"
    server = make_sidecar_server("127.0.0.1", 0, home=home, token=token)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sidecar_url = f"http://127.0.0.1:{server.server_port}"
    write_runtime_config(home, broker_url, owner_url=sidecar_url, owner_token=token)
    sidecar = LocalSidecar(home)
    sidecar.state.register_identity(user_id, team_id=team_id, display_name=display_name)
    sidecar.refresh_identity_binding()
    assert sidecar._register_owner_endpoint(sidecar.state.require_identity())["status"] == "ok"
    sidecar.setup_identity(user_id, display_name=display_name)
    return server, sidecar


def test_cli_full_access_flags_for_codex_and_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    extra = tmp_path / "bundle_dir"
    ws.mkdir()
    extra.mkdir()
    fake_codex = tmp_path / "codex.exe"
    fake_claude = tmp_path / "claude.exe"
    fake_codex.write_text("fake", encoding="utf-8")
    fake_claude.write_text("fake", encoding="utf-8")

    monkeypatch.setattr(agent_launcher, "codex_executable", lambda _env=None: str(fake_codex))
    monkeypatch.setattr(agent_launcher, "claude_cli_executable", lambda _env=None: str(fake_claude))
    monkeypatch.setattr(agent_launcher, "codex_no_daemon_support", lambda _exe: True)
    monkeypatch.setattr(agent_launcher, "codex_bypass_hook_trust_support", lambda _exe: True)

    prompt = f"{COLLABORATION_INBOUND_PREFIX}\n审核策划代码与表改动"
    sid = "11111111-2222-3333-4444-555555555555"

    # Codex interactive new
    c_int = build_agent_cli_argv(
        agent="codex",
        workspace_path=ws,
        prompt_text=prompt,
        mode="interactive",
        permission_mode="full_access",
        add_dirs=[str(extra)],
    )
    assert "--dangerously-bypass-approvals-and-sandbox" in c_int
    assert "--dangerously-bypass-hook-trust" in c_int
    assert "--add-dir" in c_int and str(extra.resolve()) in c_int
    if os.name == "nt":
        assert c_int[1] == "--no-daemon"

    # Codex interactive resume
    c_res = build_agent_cli_argv(
        agent="codex",
        workspace_path=ws,
        prompt_text=prompt,
        mode="interactive",
        resume_session_id=sid,
        permission_mode="full_access",
        add_dirs=[str(extra)],
    )
    assert "resume" in c_res
    assert "--dangerously-bypass-approvals-and-sandbox" in c_res
    assert "--add-dir" in c_res

    # Codex quick_query new & resume
    c_exec = build_agent_cli_argv(
        agent="codex",
        workspace_path=ws,
        prompt_text=prompt,
        mode="quick_query",
        permission_mode="full_access",
        add_dirs=[str(extra)],
    )
    assert c_exec[1] == "exec"
    assert "--dangerously-bypass-approvals-and-sandbox" in c_exec
    assert "--add-dir" in c_exec

    c_exec_res = build_agent_cli_argv(
        agent="codex",
        workspace_path=ws,
        prompt_text=prompt,
        mode="quick_query",
        resume_session_id=sid,
        permission_mode="full_access",
        add_dirs=[str(extra)],
    )
    assert c_exec_res[1:3] == ["exec", "resume"]
    assert "--dangerously-bypass-approvals-and-sandbox" in c_exec_res
    assert "--add-dir" not in c_exec_res

    # Claude Code new & resume
    cl_new = build_agent_cli_argv(
        agent="claude-code",
        workspace_path=ws,
        prompt_text=prompt,
        permission_mode="full_access",
        add_dirs=[str(extra)],
    )
    assert cl_new[1] == "--dangerously-skip-permissions"
    assert "--add-dir" in cl_new and str(extra.resolve()) in cl_new

    cl_res = build_agent_cli_argv(
        agent="claude-code",
        workspace_path=ws,
        prompt_text=prompt,
        resume_session_id=sid,
        permission_mode="full_access",
    )
    assert "--dangerously-skip-permissions" in cl_res
    assert "--resume" in cl_res and sid in cl_res

    # Forbidden ephemeral flags are still never present
    for argv in (c_int, c_res, c_exec, c_exec_res, cl_new, cl_res):
        lowered = [p.casefold() for p in argv]
        for forbidden in FORBIDDEN_COLLABORATION_CLI_FLAGS:
            assert forbidden not in lowered

    # Runner script records full_access mode clearly
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    paths.ensure()
    launched = VisibleAgentLauncher(paths).launch(
        actor_user_id="gz10002",
        agent="codex",
        workspace_path=ws,
        prompt_text=prompt,
        handoff_id="work-handoff_perm",
        mode="interactive",
        permission_mode="full_access",
        add_dirs=[str(extra)],
        dry_run=True,
    )
    assert launched["status"] == "ok"
    assert launched["permission_mode"] == "full_access"
    assert "--dangerously-bypass-approvals-and-sandbox" in launched["cli_argv_preview"]


def test_stdlib_xlsx_diff_handles_game_multi_row_headers_and_key_alignment() -> None:
    old_xlsx = _make_xlsx_bytes(
        {
            "Skill": [
                ["技能编号", "技能名", "冷却毫秒", "伤害倍率"],
                ["id", "name", "cooldown_ms", "damage_rate"],
                ["1001", "火球术", "3000", "120"],
                ["1002", "冰霜箭", "2500", "100"],
                ["1003", "旧技能", "5000", "80"],
            ]
        }
    )
    # Insert a new row in the middle (1001_5), modify 1002 cooldown & damage, delete 1003
    new_xlsx = _make_xlsx_bytes(
        {
            "Skill": [
                ["技能编号", "技能名", "冷却毫秒", "伤害倍率"],
                ["id", "name", "cooldown_ms", "damage_rate"],
                ["1001", "火球术", "3000", "120"],
                ["10015", "连环火球", "4000", "160"],
                ["1002", "冰霜箭", "1800", "150"],
            ],
            "Buff": [
                ["id", "duration"],
                ["201", "5000"],
            ],
        }
    )

    parsed = parse_xlsx_bytes(new_xlsx)
    assert "Skill" in parsed and "Buff" in parsed
    diff = diff_xlsx_bytes(old_xlsx, new_xlsx, rel_path="Skill.xlsx")
    assert diff["status"] == "ok"
    assert diff["sheets_changed"] == 2
    assert diff["rows_added"] == 2  # 10015 + Buff 201
    assert diff["rows_modified"] == 1  # Only 1002 modified (1001 NOT falsely shifted!)
    assert diff["rows_deleted"] == 1  # 1003 deleted
    md = diff["markdown"]
    assert "按首列主键对齐" in md
    assert "cooldown_ms(冷却毫秒): `2500` → `1800`" in md
    assert "damage_rate(伤害倍率): `100` → `150`" in md
    assert "[+ID=10015" in md
    assert "[-ID=1003" in md
    assert "Buff" in md


def test_build_and_extract_change_bundle_across_code_shader_excel_and_binary(tmp_path: Path) -> None:
    proj_root = tmp_path / "proj"
    lua_repo = proj_root / "qz_luaworkspace"
    cfg_repo = proj_root / "qz_config"
    _init_git_repo(lua_repo, "https://git.example.test/team/qz_luaworkspace.git")
    _init_git_repo(cfg_repo, "https://git.example.test/team/qz_config.git")

    (lua_repo / "Battle.lua").write_text("local cd = 3000\nreturn cd\n", encoding="utf-8")
    (lua_repo / "Icon.png.meta").write_text(
        "fileFormatVersion: 2\nguid: 1234567890abcdef1234567890abcdef\ntimeCreated: 1000\n",
        encoding="utf-8",
    )
    _git_commit_all(lua_repo)

    (cfg_repo / "Skill.xlsx").write_bytes(
        _make_xlsx_bytes({"Skill": [["id", "power"], ["101", "100"]]})
    )
    _git_commit_all(cfg_repo)

    # Local modifications: code + new shader + noisy meta + binary texture + blocked .env + Excel edit
    (lua_repo / "Battle.lua").write_text("local cd = 1800\nreturn cd\n", encoding="utf-8")
    (lua_repo / "Glow.shader").write_text('Shader "Custom/Glow" { SubShader {} }\n', encoding="utf-8")
    (lua_repo / "Icon.png.meta").write_text(
        "fileFormatVersion: 2\nguid: 1234567890abcdef1234567890abcdef\ntimeCreated: 9999\n",
        encoding="utf-8",
    )
    (lua_repo / "Preview.png").write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
    (lua_repo / ".env").write_text("SECRET_KEY=do_not_pack\n", encoding="utf-8")
    (cfg_repo / "Skill.xlsx").write_bytes(
        _make_xlsx_bytes({"Skill": [["id", "power"], ["101", "150"], ["102", "200"]]})
    )

    media_root = tmp_path / "media-out"
    bundle = build_local_change_bundle(
        workspace_root=lua_repo,
        workspace_id="ws-qz",
        media_root=media_root,
        policies=LocalPolicies(),
        mode="auto",
        include_related_repos=True,
    )
    assert bundle["status"] == "ok", bundle
    assert bundle["media_entry"]["file_name"] == CHANGE_BUNDLE_FILENAME
    summary = bundle["summary"]
    assert summary["repo_count"] == 2
    assert summary["patch_files"] == 2  # Battle.lua + Glow.shader (noisy Icon.png.meta filtered!)
    assert summary["excel_diff_files"] == 1  # Skill.xlsx
    assert summary["blob_files"] == 2  # Preview.png + Skill.xlsx original

    zip_path = media_root / bundle["media_entry"]["media_id"]
    extracted = extract_change_bundle(zip_path, tmp_path / "extracted")
    assert extracted["status"] == "ok"
    assert Path(extracted["manifest_path"]).is_file()
    assert Path(extracted["summary_path"]).is_file()
    assert len(extracted["patch_files"]) == 1
    assert len(extracted["diff_files"]) == 1
    assert len(extracted["blob_files"]) == 2

    patch_text = Path(extracted["patch_files"][0]).read_text(encoding="utf-8")
    assert "local cd = 1800" in patch_text
    assert 'Shader "Custom/Glow"' in patch_text
    assert "SECRET_KEY" not in patch_text
    assert "Icon.png.meta" not in patch_text

    excel_md = Path(extracted["diff_files"][0]).read_text(encoding="utf-8")
    assert "power: `100` → `150`" in excel_md
    assert "+ID=102" in excel_md

    # Zip-slip attack must be rejected
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "boom")
    with pytest.raises(ValueError, match="change_bundle_unsafe_member_path"):
        extract_change_bundle(evil_zip, tmp_path / "safe-out")


def test_end_to_end_handoff_with_change_bundle_and_full_access_cli_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_MCP_SURFACE", "consumer")
    monkeypatch.setenv("SHARED_CONTEXT_DESKTOP_POPUP", "0")
    monkeypatch.setenv("SHARED_CONTEXT_COLLABORATION_POLL_SECONDS", "0")

    fake_codex = tmp_path / "codex.exe"
    fake_codex.write_text("fake", encoding="utf-8")
    monkeypatch.setattr(agent_launcher, "codex_executable", lambda _env=None: str(fake_codex))
    monkeypatch.setattr(agent_launcher, "codex_no_daemon_support", lambda _exe: False)
    monkeypatch.setattr(agent_launcher, "codex_bypass_hook_trust_support", lambda _exe: False)

    broker = start_broker(tmp_path / "team")
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    srv_a = srv_b = None

    try:
        srv_a, sidecar_a = _start_live_sidecar(tmp_path / "home-a", broker_url, user_id="gz20001", display_name="策划小王")
        srv_b, sidecar_b = _start_live_sidecar(tmp_path / "home-b", broker_url, user_id="gz20002", display_name="程序老李")

        ws_a = tmp_path / "a-proj" / "qz_luaworkspace"
        cfg_a = tmp_path / "a-proj" / "qz_config"
        ws_b = tmp_path / "b-proj" / "qz_luaworkspace"
        _init_git_repo(ws_a, "https://git.example.test/team/qz_luaworkspace.git")
        _init_git_repo(cfg_a, "https://git.example.test/team/qz_config.git")
        ws_b.mkdir(parents=True)

        (ws_a / "SkillLogic.lua").write_text("function cast() return 1 end\n", encoding="utf-8")
        _git_commit_all(ws_a)
        (cfg_a / "Skill.xlsx").write_bytes(_make_xlsx_bytes({"Skill": [["id", "cd"], ["1", "3000"]]}))
        _git_commit_all(cfg_a)

        # Planner modifies Lua + Excel locally (uncommitted)
        (ws_a / "SkillLogic.lua").write_text("function cast() return 2 end\n", encoding="utf-8")
        (cfg_a / "Skill.xlsx").write_bytes(_make_xlsx_bytes({"Skill": [["id", "cd"], ["1", "1500"]]}))

        sidecar_a.state.enable_workspace(ws_a, workspace_id="proj-qz")
        sidecar_b.state.enable_workspace(ws_b, workspace_id="proj-qz")
        assert sidecar_a.team.ensure_workspace_project(
            workspace_id="proj-qz", display_name="QZ Game", aliases=[], repo_fingerprints=[]
        )["status"] == "ok"

        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_a)
        v2_server = mcp_server.build_mcp_server()
        sent = call_mcp_tool(
            "handoff_work_intent",
            {
                "action": "handoff",
                "workspace_path": str(ws_a),
                "intent_type": "general_intent",
                "collaboration_mode": "handoff",
                "title": "技能冷却修改方案请审核",
                "goal": "已修改本地 Lua 逻辑和 Skill.xlsx，请帮我审核能否合入",
                "next_action": "审核变更包中的代码补丁和配表差异并反馈问题",
                "recipients": ["程序老李"],
                "include_local_changes": "auto",
                "include_related_repos": True,
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert sent["status"] == "ok", sent
        handoff_id = sent["handoff_id"]

        # B reads the handoff via MCP v2 -> bundle auto-downloads and auto-extracts!
        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar_b)
        detail = call_mcp_tool(
            "inbox_work_intents",
            {"action": "read", "handoff_id": handoff_id},
            server=v2_server,
        )
        assert detail["status"] == "ok", detail
        assert detail["intent"]["change_bundle"]["total_files"] == 2
        extracted = detail["change_bundle_extracted"]
        assert extracted["status"] == "ok"
        assert len(extracted["patch_files"]) == 1
        assert len(extracted["diff_files"]) == 1
        assert "return 2" in Path(extracted["patch_files"][0]).read_text(encoding="utf-8")
        assert "cd: `3000` → `1500`" in Path(extracted["diff_files"][0]).read_text(encoding="utf-8")

        # B launches visible Codex CLI from popup: defaults to full_access AND adds extracted dir!
        pending = sidecar_b.pending_collaboration_notifications()
        assert pending["collaboration_cli_permission_mode"] == "full_access"
        launched = sidecar_b.handle_collaboration_popup_action(
            {
                "action": "launch",
                "event_key": f"handoff:{handoff_id}",
                "handoff_id": handoff_id,
                "agent": "codex",
                "mode": "interactive",
                "workspace_path": str(ws_b),
            },
            dry_run=True,
        )
        assert launched["status"] == "ok", launched
        assert launched["permission_mode"] == "full_access"
        assert "--dangerously-bypass-approvals-and-sandbox" in launched["cli_argv_preview"]
        assert "--add-dir" not in launched["cli_argv_preview"] or extracted["extracted_dir"] in launched["cli_argv_preview"]

        # Verify actual prompt archive mentions the change bundle
        archived_prompt = Path(launched["prompt_archive_path"]).read_text(encoding="utf-8")
        assert "change-bundle.zip" in archived_prompt or "manifest.json" in archived_prompt

        # Verify _build_handoff_prompt_and_media with download_images=True extracts bundle and returns extra_dirs
        live_prompt, _, _, live_extra_dirs = sidecar_b.collaboration._build_handoff_prompt_and_media(
            handoff_id,
            workspace_label=str(ws_b),
            expect_reply=False,
            download_images=True,
        )
        assert extracted["extracted_dir"] in live_extra_dirs
        assert extracted["manifest_path"] in live_prompt
        assert extracted["patch_files"][0] in live_prompt
        assert extracted["diff_files"][0] in live_prompt

        # B can also toggle permission mode to default via MCP v2 shared_context_setup
        toggled = call_mcp_tool(
            "shared_context_setup",
            {
                "action": "set_permissions",
                "workspace_path": str(ws_b),
                "options": {"collaboration_cli_permission_mode": "default"},
                "confirmed_by_user": True,
            },
            server=v2_server,
        )
        assert toggled["status"] == "ok", toggled
        assert sidecar_b.state.get_policies().collaboration_cli_permission_mode == "default"
    finally:
        if srv_a is not None:
            stop_server(srv_a)
        if srv_b is not None:
            stop_server(srv_b)
        stop_server(broker)


def test_explicit_change_paths_and_non_git_workspace_packaging(tmp_path: Path) -> None:
    ws = tmp_path / "plain-workspace"
    ws.mkdir()
    (ws / "Effect.shader").write_text('Shader "Test/FX" {}\n', encoding="utf-8")
    (ws / "Doc.md").write_text("# Design Notes\n", encoding="utf-8")
    (ws / "IgnoreMe.txt").write_text("do not include\n", encoding="utf-8")

    media_root = tmp_path / "media-out"
    bundle = build_local_change_bundle(
        workspace_root=ws,
        workspace_id="ws-plain",
        media_root=media_root,
        policies=LocalPolicies(),
        mode="paths",
        change_paths=["Effect.shader", "Doc.md"],
    )
    assert bundle["status"] == "ok", bundle
    assert bundle["summary"]["total_files"] == 2
    assert bundle["summary"]["patch_files"] == 2

    extracted = extract_change_bundle(
        media_root / bundle["media_entry"]["media_id"],
        tmp_path / "plain-extracted",
    )
    assert extracted["status"] == "ok"
    patch_content = Path(extracted["patch_files"][0]).read_text(encoding="utf-8")
    assert 'Shader "Test/FX"' in patch_content
    assert "# Design Notes" in patch_content
    assert "do not include" not in patch_content


def test_central_change_bundle_media_ttl_purge(tmp_path: Path) -> None:
    from shared_context.central.broker import TeamBroker
    from shared_context.central.work_intent import CentralWorkHandoffs
    from shared_context.contracts.governance import AuthenticatedPrincipal

    broker = TeamBroker(tmp_path / "team")
    principal = AuthenticatedPrincipal(user_id="gz10001", endpoint_id="dev-1", team_id="team-ttl")
    assert broker.project_service.ensure_workspace_project(
        principal,
        workspace_id="ws-ttl",
        display_name="TTL Project",
    )["status"] == "ok"
    svc = CentralWorkHandoffs(broker.paths.team_root / "work-handoffs" / "state.db", broker.scope_directory)

    payload_bytes = b"PK\x05\x06" + b"\x00" * 18
    import hashlib

    mid = hashlib.sha256(payload_bytes).hexdigest()
    snap = {
        "handoff_id": "work-handoff_ttl1",
        "intent_id": "work-intent_ttl1",
        "intent_revision": 1,
        "workspace_id": "ws-ttl",
        "intent": {
            "intent_type": "general_intent",
            "title": "TTL test",
            "goal": "Check TTL purge",
            "next_action": "Review",
            "media": [{"media_id": mid, "file_name": CHANGE_BUNDLE_FILENAME, "size_bytes": len(payload_bytes)}],
        },
        "recipients": [{"kind": "user", "ref": "gz10001"}],
    }
    res = svc.publish(
        principal,
        snap,
        lambda _: True,
        stream=io.BytesIO(payload_bytes),
        stream_size=len(payload_bytes),
    )
    assert res["status"] == "ok"
    stored_file = svc._media_directory("team-ttl", "work-handoff_ttl1") / mid
    assert stored_file.is_file()

    # Fresh bundle is NOT purged
    assert svc.purge_expired_change_bundle_media(ttl_days=14) == 0
    assert stored_file.is_file()

    # Backdate mtime by 20 days -> purged cleanly while handoff record remains readable
    old_mtime = time.time() - 20 * 86400.0
    os.utime(stored_file, (old_mtime, old_mtime))
    assert svc.purge_expired_change_bundle_media(ttl_days=14) == 1
    assert not stored_file.is_file()
    assert svc.read(principal, "work-handoff_ttl1", lambda _: True)["status"] == "ok"
