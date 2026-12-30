from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import zipfile
from typing import Any

import pytest

from helpers import start_broker, stop_server, write_runtime_config
from shared_context.central.playbooks import CentralPlaybooksService
from shared_context.contracts.conflict_review import recommended_exchange_mode
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from shared_context.contracts.models import LocalPolicies
from shared_context.contracts.playbooks import (
    clean_error_signatures,
    normalize_error_signature,
)
from shared_context.plugin.change_bundle import (
    build_bundled_excel_diff,
    build_local_change_bundle,
    extract_change_bundle,
    probe_extracted_change_bundle,
)
from shared_context.plugin.git_wip_scanner import discover_git_repo_info
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.playbooks.anchor_health import (
    evaluate_playbooks_anchor_health,
    extract_repo_anchor_paths,
    render_playbook_as_repo_skill,
    write_promoted_skill,
)
from shared_context.plugin.playbooks.engine import passes_fast_filter
from shared_context.plugin.playbooks.trace_extractor import (
    extract_trace_from_jsonl,
    inspect_jsonl_pitfall_funnel,
)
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


def _make_xlsx(rows: list[list[str]], sheet_name: str = "Skill") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        row_xml_parts: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            cells = []
            for c_idx, val in enumerate(row):
                col = chr(ord("A") + c_idx)
                cells.append(f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{val}</t></is></c>')
            row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{''.join(row_xml_parts)}</sheetData></worksheet>",
        )
    return buf.getvalue()


def _start_live_sidecar(
    home: Path,
    broker_url: str,
    *,
    user_id: str,
    display_name: str,
    team_id: str = "team-s1s4",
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


class _MemScopes(GovernedScopeDirectory):
    def __init__(self, memberships: dict[str, set[str]]) -> None:
        self._m = {k: set(v) for k, v in memberships.items()}

    def collect_authorized_governed_scopes(
        self,
        principal: AuthenticatedPrincipal,
        operation: str = "read",
    ) -> dict[str, Any]:
        return {
            "items": [
                {
                    "scope_ref": f"project:{pid}",
                    "scope_type": "project",
                    "subject_id": pid,
                    "team_id": principal.team_id,
                    "lifecycle_status": "active",
                }
                for pid in sorted(self._m.get(principal.user_id, set()))
            ],
            "catalog_revision": 1,
        }


# ---------------------------------------------------------------------------
# S1: Zero-LLM Fast Excel Conflict Diff Channel
# ---------------------------------------------------------------------------


def test_s1_excel_fast_conflict_diff_caps_and_live_relay(tmp_path: Path) -> None:
    assert recommended_exchange_mode(["Tables/Skill.xlsx"]) == "excel_diff"
    assert recommended_exchange_mode(["Tables/Old.xls"]) == "ask_ai"
    assert recommended_exchange_mode(["Scripts/Skill.lua"]) == "patch"

    v1 = _make_xlsx([["ID", "Name", "Cooldown"], ["1001", "Fireball", "5"], ["1002", "Frost", "8"]])
    v2 = _make_xlsx([["ID", "Name", "Cooldown"], ["1001", "Fireball", "3"], ["1002", "Frost", "8"], ["1003", "Blink", "12"]])

    repo = _init_git_repo(
        tmp_path / "cfg_unit",
        origin_url="https://git.internal/game/qz_config.git",
        files={"Skill.xlsx": v1, "Legacy.xls": b"legacy-biff", "Big.xlsx": v1},
    )
    (repo / "Skill.xlsx").write_bytes(v2)
    (repo / "Big.xlsx").write_bytes(b"X" * 3000)

    bundle = build_bundled_excel_diff(
        repo,
        ["Skill.xlsx", "Legacy.xls", "Big.xlsx"],
        max_file_bytes=2048,
    )
    assert bundle["status"] == "ok"
    assert bundle["files_included"] == ["Skill.xlsx"]
    assert "ID=1001" in bundle["excel_diff_text"]
    assert "`5` → `3`" in bundle["excel_diff_text"]
    assert "Blink" in bundle["excel_diff_text"]
    assert "零模型解析器" in bundle["excel_diff_text"]
    skipped_reasons = {item["rel_path"]: item["reason"] for item in bundle["files_skipped"]}
    assert skipped_reasons["Legacy.xls"] == "not_fast_diff_xlsx"
    assert skipped_reasons["Big.xlsx"] == "excel_too_large"

    # End-to-end live Broker + 2 Sidecars with excel_diff + 2h grant auto-response
    broker_srv = start_broker(tmp_path / "broker")
    broker_url = f"http://127.0.0.1:{broker_srv.server_port}"
    srv_a, sc_a = _start_live_sidecar(tmp_path / "a_home", broker_url, user_id="gz20001", display_name="策划甲")
    srv_b, sc_b = _start_live_sidecar(tmp_path / "b_home", broker_url, user_id="gz20002", display_name="策划乙")
    try:
        origin = "https://git.internal/game/qz_config_live.git"
        a_repo = _init_git_repo(tmp_path / "a_cfg", origin_url=origin, files={"Skill.xlsx": v1})
        b_repo = _init_git_repo(tmp_path / "b_cfg", origin_url=origin, files={"Skill.xlsx": v1})
        sc_a.state.enable_workspace(a_repo, workspace_id="qz_config_live")
        sc_b.state.enable_workspace(b_repo, workspace_id="qz_config_live")
        assert sc_a.team.ensure_workspace_project(
            workspace_id="qz_config_live", display_name="Config", aliases=[], repo_fingerprints=[]
        )["status"] == "ok"

        (a_repo / "Skill.xlsx").write_bytes(_make_xlsx([["ID", "Name", "Cooldown"], ["1001", "Fireball", "4"], ["1002", "Frost", "8"]]))
        (b_repo / "Skill.xlsx").write_bytes(v2)
        assert sc_b.sync_conflict_presence(force=True)["synced"] == 1

        rev = sc_a.review_conflicts(str(a_repo), wait_seconds=0.0, goal="调整火球术冷却")
        assert rev["status"] == "ok"
        rid = rev["review_id"]

        # Carol/B responds via zero-LLM excel_diff with 2h remember_grant
        b_info = discover_git_repo_info(b_repo)
        assert b_info is not None
        resp = sc_b.respond_conflict_review(
            review_id=rid,
            response_mode="excel_diff",
            repo_key=b_info["repo_key"],
            files=["Skill.xlsx"],
            requester_user_id="gz20001",
            remember_grant=True,
        )
        assert resp["status"] == "ok"
        assert resp["response_mode"] == "excel_diff"

        status = sc_a.get_conflict_review_status(rid, consume_payloads=True)
        assert status["review_status"] == "completed"
        peer = status["peers"][0]
        assert peer["response_mode"] == "excel_diff"
        assert "`5` → `3`" in peer["excel_diff_text"]
        assert "Skill.xlsx" in peer["summary_text"]
        assert any("零模型快通道" in r for r in status["recommendations"])

        # Burn-after-read verified on second poll
        status2 = sc_a.get_conflict_review_status(rid, consume_payloads=True)
        assert status2["peers"][0].get("payload_expired_or_consumed") is True
        assert "Skill.xlsx" in status2["peers"][0]["summary_text"]

        # Active 2h grant allows instant auto-response for subsequent excel_diff check!
        assert sc_b.conflicts.can_auto_respond_from_grant(
            {
                "review_id": "crev_abcdef123456",
                "requester_user_id": "gz20001",
                "repo_key": b_info["repo_key"],
                "files": ["Skill.xlsx"],
            }
        ) is True

        # Corrupt xlsx triggers structured fallback_required instead of crashing
        (b_repo / "Skill.xlsx").write_bytes(b"not-a-valid-zip")
        rev2 = sc_a.review_conflicts(str(a_repo), wait_seconds=0.0, goal="二次检查")
        fb = sc_b.respond_conflict_review(
            review_id=rev2["review_id"],
            response_mode="excel_diff",
            repo_key=b_info["repo_key"],
            files=["Skill.xlsx"],
            requester_user_id="gz20001",
            allow_ai_fallback=False,
        )
        assert fb["status"] == "fallback_required"
        assert fb["fallback_mode"] == "ask_ai"
    finally:
        stop_server(srv_a)
        stop_server(srv_b)
        stop_server(broker_srv)


# ---------------------------------------------------------------------------
# S2: Zero-Pollution Local Change Bundle Dry-Run Probe
# ---------------------------------------------------------------------------


def test_s2_change_bundle_zero_pollution_merge_probe(tmp_path: Path) -> None:
    origin = "https://git.internal/game/qz_lua.git"
    base_lua = "local a = 1\nlocal b = 2\nlocal c = 3\nlocal d = 4\n"
    sender_repo = _init_git_repo(tmp_path / "sender", origin_url=origin, files={"Skill.lua": base_lua})
    clean_recv = _init_git_repo(tmp_path / "recv_clean", origin_url=origin, files={"Skill.lua": base_lua})
    conflict_recv = _init_git_repo(tmp_path / "recv_conflict", origin_url=origin, files={"Skill.lua": base_lua})

    # Sender edits line 1; clean_recv edits line 4 (disjoint); conflict_recv edits line 1 (collision!)
    (sender_repo / "Skill.lua").write_text("local a = 100\nlocal b = 2\nlocal c = 3\nlocal d = 4\n", encoding="utf-8", newline="\n")
    clean_before = "local a = 1\nlocal b = 2\nlocal c = 3\nlocal d = 400\n"
    conflict_before = "local a = 999\nlocal b = 2\nlocal c = 3\nlocal d = 4\n"
    (clean_recv / "Skill.lua").write_text(clean_before, encoding="utf-8", newline="\n")
    (conflict_recv / "Skill.lua").write_text(conflict_before, encoding="utf-8", newline="\n")

    built = build_local_change_bundle(
        workspace_root=sender_repo,
        workspace_id="ws_lua",
        media_root=tmp_path / "media",
        policies=LocalPolicies(),
        mode="auto",
    )
    assert built["status"] == "ok"
    media_id = built["media_entry"]["media_id"]
    zip_candidates = list((tmp_path / "media").rglob(f"*{media_id}*"))
    assert zip_candidates
    extracted = extract_change_bundle(zip_candidates[0], tmp_path / "extracted")
    assert extracted["status"] == "ok"
    manifest = extracted["manifest"]
    rk = discover_git_repo_info(sender_repo)["repo_key"]

    # 1. Clean disjoint merge -> green verdict & working tree untouched!
    p_clean = probe_extracted_change_bundle(
        Path(extracted["extracted_dir"]),
        manifest,
        {rk: clean_recv},
    )
    assert p_clean["status"] == "ok"
    assert p_clean["verdict"] == "clean"
    assert p_clean["auto_mergeable_count"] == 1
    assert p_clean["conflict_file_count"] == 0
    assert (clean_recv / "Skill.lua").read_text(encoding="utf-8") == clean_before

    # 2. Overlapping edit -> red conflict verdict & working tree untouched!
    p_conflict = probe_extracted_change_bundle(
        Path(extracted["extracted_dir"]),
        manifest,
        {rk: conflict_recv},
    )
    assert p_conflict["status"] == "ok"
    assert p_conflict["verdict"] == "conflict"
    assert p_conflict["conflict_file_count"] == 1
    assert (conflict_recv / "Skill.lua").read_text(encoding="utf-8") == conflict_before

    # 3. Missing local repo -> amber warning verdict
    p_missing = probe_extracted_change_bundle(
        Path(extracted["extracted_dir"]),
        manifest,
        {},
    )
    assert p_missing["verdict"] == "warning"
    assert p_missing["missing_repo_count"] == 1


# ---------------------------------------------------------------------------
# S3: 5-Gate Pitfall Immunity Funnel + Central Anti-Bloat + Benchmark Script
# ---------------------------------------------------------------------------


def test_s3_pitfall_five_gate_funnel_central_caps_and_benchmark(tmp_path: Path) -> None:
    # 1. Error signature scrubbing strips local paths, secrets, line numbers, long IDs
    raw_sig = r"cmd:python ExportCombatConfig.py|KeyError: skill_99887766 at C:\Users\alice\proj\a.py:42 sk-abcdef1234567890abcd"
    norm = normalize_error_signature(raw_sig)
    assert "C:\\" not in norm
    assert "sk-abcdef" not in norm
    assert ":42" not in norm
    assert "<id>" in norm
    assert clean_error_signatures([raw_sig, raw_sig]) == [norm]

    # 2. Multi-turn JSONL exercising all 4 local funnel gates
    jsonl = tmp_path / "session_pitfall.jsonl"
    lines = [
        {"type": "message", "role": "user", "content": "帮我导一下战斗技能表并修一下报错"},
        # Noise A: Blacklisted SyntaxError (must drop at Gate 1a)
        {"type": "function_call", "call_id": "c1", "name": "run_command", "arguments": '{"command": "python Tools/ExportCombatConfig.py"}'},
        {"type": "function_call_output", "call_id": "c1", "output": "Command exited with code 1\nSyntaxError: invalid syntax"},
        # Noise B: Blacklisted HTTP 429 (must drop at Gate 1a)
        {"type": "function_call", "call_id": "c2", "name": "run_command", "arguments": '{"command": "python Tools/ExportCombatConfig.py"}'},
        {"type": "function_call_output", "call_id": "c2", "output": "Command exited with code 1\nHTTP 429 Too Many Requests"},
        # Noise C: Whitelisted but trivial 1-shot self-fix in same turn (must drop at Gate 2 pain)
        {"type": "function_call", "call_id": "c3", "name": "run_command", "arguments": '{"command": "python Tools/CheckIcons.py"}'},
        {"type": "function_call_output", "call_id": "c3", "output": "Command exited with code 1\nValueError: icon_size"},
        {"type": "function_call", "call_id": "c4", "name": "run_command", "arguments": '{"command": "python Tools/CheckIcons.py"}'},
        {"type": "function_call_output", "call_id": "c4", "output": "Command exited with code 0\nOK"},
        # Noise D: Whitelisted + repeats 2x, NEVER resolved (must drop at Gate 3 resolved-only)
        {"type": "function_call", "call_id": "c5", "name": "unityMCP:manage_scene", "arguments": '{"action": "load"}'},
        {"type": "function_call_output", "call_id": "c5", "is_error": True, "output": "UnityException: Scene not in build settings"},
        {"type": "function_call", "call_id": "c6", "name": "unityMCP:manage_scene", "arguments": '{"action": "load"}'},
        {"type": "function_call_output", "call_id": "c6", "is_error": True, "output": "UnityException: Scene not in build settings"},
        # Real Pitfall: Fails 2x on ExportCombatConfig.py KeyError, then resolves on 3rd call!
        {"type": "function_call", "call_id": "c7", "name": "run_command", "arguments": '{"command": "python Tools/ExportCombatConfig.py"}'},
        {"type": "function_call_output", "call_id": "c7", "output": "Command exited with code 1\nKeyError: 'skill_id'"},
        {"type": "message", "role": "user", "content": "不要直接改 JSON，先在 Skill.xlsx 补主键列再重跑"},
        {"type": "function_call", "call_id": "c8", "name": "run_command", "arguments": '{"command": "python Tools/ExportCombatConfig.py"}'},
        {"type": "function_call_output", "call_id": "c8", "output": "Command exited with code 1\nKeyError: 'skill_id'"},
        {"type": "function_call", "call_id": "c9", "name": "run_command", "arguments": '{"command": "python Tools/ExportCombatConfig.py"}'},
        {"type": "function_call_output", "call_id": "c9", "output": "Command exited with code 0\nExported 120 rows"},
    ]
    jsonl.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines), encoding="utf-8")

    funnel = inspect_jsonl_pitfall_funnel(jsonl, agent_name="codex", workspace_id="ws1", project_id="proj_combat")
    assert funnel["raw_tool_failures"] == 7
    assert funnel["blacklisted_failures"] == 2
    assert funnel["whitelisted_failures"] == 5
    assert funnel["pain_passed"] == 2  # UnityException + ExportCombatConfig (CheckIcons dropped!)
    assert funnel["resolved_passed"] == 1  # Only ExportCombatConfig resolved (UnityException dropped!)
    assert len(funnel["error_signatures"]) == 1
    assert "ExportCombatConfig.py" in funnel["error_signatures"][0]
    assert "KeyError" in funnel["error_signatures"][0]

    trace = extract_trace_from_jsonl(jsonl, agent_name="codex", workspace_id="ws1", project_id="proj_combat")
    assert trace is not None
    ok, reason = passes_fast_filter(trace)
    assert ok is True
    assert reason == "resolved_pitfall"

    # 3. Central Gate 5: signature dedup merge, exact search boost, and project cap!
    scopes = _MemScopes({"gz1001": {"proj_combat"}, "gz1002": {"proj_combat"}})
    svc = CentralPlaybooksService(
        tmp_path / "central",
        scope_directory=scopes,
        max_active_guardrails_per_project=2,
    )
    p1 = AuthenticatedPrincipal(team_id="team-1", user_id="gz1001", endpoint_id="ep1", roles=("member",))
    p2 = AuthenticatedPrincipal(team_id="team-1", user_id="gz1002", endpoint_id="ep2", roles=("member",))
    svc.route_permissions.set_enabled(p1, True)

    r1 = svc.upsert(
        p1,
        {
            "project_id": "proj_combat",
            "kind": "guardrail",
            "title": "导表缺少 skill_id 主键列报错解药",
            "summary": "ExportCombatConfig.py KeyError skill_id 修复方法",
            "tools_used": ["cmd:python Tools/ExportCombatConfig.py"],
            "error_signatures": ["cmd:python ExportCombatConfig.py|KeyError|skill_id"],
            "body": "## 解决\n先补齐 Skill.xlsx 第一列主键后再执行导表脚本。",
        },
    )
    assert r1["status"] == "ok" and r1["action"] == "created"

    # Same owner upserts overlapping error_signature -> merged in place, no duplicate file!
    r1_dup = svc.upsert(
        p1,
        {
            "project_id": "proj_combat",
            "kind": "guardrail",
            "title": "导表 KeyError 重复触发",
            "summary": "补充说明",
            "error_signatures": [
                "cmd:python ExportCombatConfig.py|KeyError|skill_id",
                "cmd:python ExportCombatConfig.py|KeyError|buff_id",
            ],
            "body": "## 解决\n补齐主键列并清除空行。",
        },
    )
    assert r1_dup["status"] == "ok"
    assert r1_dup["action"] == "merged"
    assert r1_dup["playbook_id"] == r1["playbook_id"]
    assert r1_dup["playbook"]["confirmed_fixes"] == 1
    assert len(r1_dup["playbook"]["error_signatures"]) == 2

    # Second distinct guardrail fills cap=2
    r2 = svc.upsert(
        p1,
        {
            "project_id": "proj_combat",
            "kind": "guardrail",
            "title": "Windows MAX_PATH 打包失败规避",
            "summary": "WinError 3 路径超长",
            "error_signatures": ["cmd:python build.py|WinError 3|MAX_PATH"],
            "body": "## 解决\n把输出目录切到短路径 f:\\t。",
        },
    )
    assert r2["status"] == "ok"

    # Third distinct guardrail hits hard project cap -> quota_exceeded!
    r3 = svc.upsert(
        p1,
        {
            "project_id": "proj_combat",
            "kind": "guardrail",
            "title": "第三个避坑卡超上限",
            "summary": "应被限额拦截",
            "error_signatures": ["cmd:python pack.py|PermissionError|locked"],
            "body": "## 解决\n关闭占用进程。",
        },
    )
    assert r3["status"] == "quota_exceeded"
    assert r3["reason"] == "project_guardrail_cap_reached"

    # Exact signature search ranks matching pitfall #1 for teammate p2!
    hits = svc.search(p2, query="ExportCombatConfig.py KeyError skill_id", project_id="proj_combat", limit=5)
    assert hits["count"] >= 1
    assert hits["results"][0]["id"] == r1["playbook_id"]

    # 4. Offline benchmark script runs read-only cleanly
    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    sys.path.insert(0, str(scripts_dir))
    import benchmark_pitfall_funnel

    bench = benchmark_pitfall_funnel.run_benchmark(jsonl_dir=str(tmp_path), sample=5)
    assert bench["status"] == "ok"
    assert bench["totals"]["raw_tool_failures"] == 7
    assert bench["totals"]["resolved_passed"] == 1
    assert bench["resolved_drop_rate_pct"] > 80.0


# ---------------------------------------------------------------------------
# S4: Consensus Origin/HEAD Stale Anchor Detection + Promote to Repo Skill
# ---------------------------------------------------------------------------


def test_s4_consensus_stale_anchor_and_promote_to_repo_skill(tmp_path: Path) -> None:
    # Build a remote bare repo + local clone where origin/main deleted a script
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare")

    work = _init_git_repo(
        tmp_path / "work",
        origin_url=str(bare),
        files={
            ".cursor/rules/combat.mdc": "# combat rules\n",
            "Tools/ExportCombatConfig.py": "print('ok')\n",
            "Tools/OldRemoved.py": "print('old')\n",
        },
    )
    _git(work, "push", "-u", "origin", "main")
    # Delete OldRemoved.py on origin/main, then check out the OLD commit locally (simulating stale local branch!)
    first_sha = _git(work, "rev-parse", "HEAD")
    (work / "Tools" / "OldRemoved.py").unlink()
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "remove old script")
    _git(work, "push", "origin", "main")
    _git(work, "checkout", first_sha)
    assert (work / "Tools" / "OldRemoved.py").is_file()  # Still exists on stale local checkout!

    pb_dict = {
        "id": "pb_anchor_01",
        "title": "战斗导表标准流程",
        "summary": "先读规则再执行导表脚本",
        "skills_used": [".cursor/rules/combat.mdc", "global-skill-name"],
        "tools_used": [
            "cmd:python Tools/ExportCombatConfig.py",
            "cmd:python Tools/OldRemoved.py",
            "unityMCP:manage_scene",
        ],
        "touched_patterns": ["Assets/Config/Combat/*.xlsx"],
        "body": "## 步骤\n1. 先读规则。\n2. 跑导表。",
    }
    anchors = extract_repo_anchor_paths(pb_dict)
    assert ".cursor/rules/combat.mdc" in anchors
    assert "Tools/ExportCombatConfig.py" in anchors
    assert "Tools/OldRemoved.py" in anchors
    assert "global-skill-name" not in anchors

    # Evaluates against origin/main (NOT stale local HEAD!) -> detects OldRemoved.py missing!
    ev = evaluate_playbooks_anchor_health(work, [pb_dict])
    assert ev["status"] == "ok"
    assert ev["ref_name"] in {"origin/HEAD", "origin/main"}
    assert len(ev["reports"]) == 1
    rep = ev["reports"][0]
    assert rep["missing_anchors"] == ["Tools/OldRemoved.py"]
    assert ".cursor/rules/combat.mdc" in rep["present_anchors"]
    assert "Tools/ExportCombatConfig.py" in rep["present_anchors"]

    # Central consensus: 1 non-maintainer does NOT mark stale; 2nd non-maintainer confirms stale!
    scopes = _MemScopes({"gz1001": {"proj_a"}, "gz1002": {"proj_a"}, "gz1003": {"proj_a"}})
    svc = CentralPlaybooksService(tmp_path / "central_s4", scope_directory=scopes)
    p1 = AuthenticatedPrincipal(team_id="team-1", user_id="gz1001", endpoint_id="ep1", roles=("member",))
    p2 = AuthenticatedPrincipal(team_id="team-1", user_id="gz1002", endpoint_id="ep2", roles=("member",))
    p3 = AuthenticatedPrincipal(team_id="team-1", user_id="gz1003", endpoint_id="ep3", roles=("member",))
    svc.route_permissions.set_enabled(p1, True)

    up = svc.upsert(p1, {**pb_dict, "project_id": "proj_a", "kind": "workflow"})
    pb_id = up["playbook_id"]
    rep_for_id = [{**rep, "playbook_id": pb_id}]

    # Single member report -> below consensus threshold (2)
    r_one = svc.report_anchor_health(p2, rep_for_id)
    assert r_one["confirmed_stale_playbooks"] == 0
    assert svc.read(p1, pb_id)["playbook"]["stale_anchors"] == []

    # Second distinct member report -> consensus reached!
    r_two = svc.report_anchor_health(p3, rep_for_id)
    assert r_two["confirmed_stale_playbooks"] == 1
    assert svc.read(p1, pb_id)["playbook"]["stale_anchors"] == ["Tools/OldRemoved.py"]

    summary = svc.stale_summary(p1, project_id="proj_a")
    assert summary["count"] == 1
    assert summary["items"][0]["playbook_id"] == pb_id

    # Owner edits playbook -> clears old stale anchor reports
    svc.apply_action(p1, pb_id, "edit", updates={"tools_used": ["cmd:python Tools/ExportCombatConfig.py"]})
    assert svc.read(p1, pb_id)["playbook"]["stale_anchors"] == []

    # Promote Playbook to repo SKILL.md and .cursor/rules/*.mdc + path safety checks
    ws_dir = tmp_path / "ws_export"
    ws_dir.mkdir()
    rendered_skill = render_playbook_as_repo_skill(pb_dict, target_format="skill_md")
    assert rendered_skill["suggested_rel_path"].startswith(".agents/skills/")
    assert rendered_skill["suggested_rel_path"].endswith("/SKILL.md")
    assert "promoted-from: pb_anchor_01" in rendered_skill["content"]

    w1 = write_promoted_skill(ws_dir, rendered_skill["suggested_rel_path"], rendered_skill["content"])
    assert w1["status"] == "ok"
    assert (ws_dir / rendered_skill["suggested_rel_path"]).is_file()

    # Duplicate write blocked unless overwrite=True
    w_dup = write_promoted_skill(ws_dir, rendered_skill["suggested_rel_path"], rendered_skill["content"])
    assert w_dup["status"] == "conflict"

    # Path traversal and non-skill directories rejected!
    assert write_promoted_skill(ws_dir, "../escape.md", "bad")["status"] == "invalid_request"
    assert write_promoted_skill(ws_dir, "src/not_a_skill.md", "bad")["status"] == "forbidden"

    rendered_mdc = render_playbook_as_repo_skill(pb_dict, target_format="cursor_mdc")
    assert rendered_mdc["suggested_rel_path"].startswith(".cursor/rules/")
    assert "Assets/Config/Combat/*.xlsx" in rendered_mdc["content"]


def test_s4_anchor_health_false_positive_guards_and_needs_review_separation(tmp_path: Path) -> None:
    bare = tmp_path / "origin_monorepo.git"
    bare.mkdir()
    _git(bare, "init", "--bare")

    work = _init_git_repo(
        tmp_path / "monorepo",
        origin_url=str(bare),
        files={
            "docs/07-guide.md": "# guide\n",
            "shared-context/scripts/publish_release.py": "print('publish')\n",
            "shared-context/scripts/build_member.py": "print('member')\n",
            "shared-context/scripts/deleted_script.py": "print('bye')\n",
        },
    )
    _git(work, "push", "-u", "origin", "main")
    # Simulate an unpushed local commit adding a new script AND an untracked local script
    (work / "shared-context" / "scripts" / "unpushed_local.py").write_text("print('ahead')\n", encoding="utf-8")
    _git(work, "add", "shared-context/scripts/unpushed_local.py")
    _git(work, "commit", "-m", "local ahead commit")
    (work / "shared-context" / "scripts" / "brand_new_untracked.py").write_text("print('untracked')\n", encoding="utf-8")

    # Simulate user-global skill installed under ~/.agents/skills/popo-doc/SKILL.md
    fake_home = tmp_path / "fake_user_home"
    global_skill = fake_home / ".agents" / "skills" / "popo-doc" / "SKILL.md"
    global_skill.parent.mkdir(parents=True, exist_ok=True)
    global_skill.write_text("# popo-doc\n", encoding="utf-8")

    pb_dict = {
        "id": "pb_monorepo_01",
        "title": "发包与文档协作流程",
        "summary": "子目录脚本 + 全局 Skill + 未推送脚本 + 真缺失脚本",
        "skills_used": [
            "docs/07-guide.md",
            ".agents/skills/popo-doc/SKILL.md",
        ],
        "tools_used": [
            "cmd:python scripts/publish_release.py",
            "cmd:python scripts/build_member.py",
            "cmd:python scripts/unpushed_local.py",
            "cmd:python scripts/brand_new_untracked.py",
            "cmd:python scripts/truly_nonexistent.py",
        ],
    }

    ev = evaluate_playbooks_anchor_health(work, [pb_dict], user_home=fake_home)
    assert ev["status"] == "ok"
    assert len(ev["reports"]) == 1
    rep = ev["reports"][0]
    # Subdirectory scripts match shared-context/scripts/* in origin/main!
    assert "scripts/publish_release.py" in rep["present_anchors"]
    assert "scripts/build_member.py" in rep["present_anchors"]
    assert "docs/07-guide.md" in rep["present_anchors"]
    # Global skill, ahead-of-origin commit, and untracked local file are NOT flagged missing!
    assert rep["missing_anchors"] == ["scripts/truly_nonexistent.py"]
    assert ev["skipped_total"] == 3

    # Verify Central: stale_anchors does NOT overload needs_review when negative votes == 0,
    # and re-reporting with empty missing_anchors clears previous stale rows for that reporter!
    scopes = _MemScopes({"gz1001": {"proj_m"}})
    svc = CentralPlaybooksService(tmp_path / "central_s4_fp", scope_directory=scopes)
    p1 = AuthenticatedPrincipal(team_id="team-1", user_id="gz1001", endpoint_id="ep1", roles=("member",))
    svc.route_permissions.set_enabled(p1, True)
    up = svc.upsert(p1, {**pb_dict, "project_id": "proj_m", "kind": "workflow", "body": "## 步骤\n1. 发布。"})
    pb_id = up["playbook_id"]

    svc.report_anchor_health(
        p1,
        [{"playbook_id": pb_id, "ref_name": "origin/main", "missing_anchors": ["scripts/truly_nonexistent.py"], "present_anchors": ["docs/07-guide.md"]}],
        maintainer_project_ids={"proj_m"},
    )
    listed = svc.list_playbooks(p1, project_id="proj_m")["playbooks"][0]
    assert listed["stale_anchors"] == ["scripts/truly_nonexistent.py"]
    assert listed["needs_review"] is False

    # Re-report clean -> purges old reporter rows so stale_anchors self-heals to []
    svc.report_anchor_health(
        p1,
        [{"playbook_id": pb_id, "ref_name": "origin/main", "missing_anchors": [], "present_anchors": ["docs/07-guide.md"]}],
        maintainer_project_ids={"proj_m"},
    )
    listed_after = svc.list_playbooks(p1, project_id="proj_m")["playbooks"][0]
    assert listed_after["stale_anchors"] == []


def test_s4_user_global_skill_exempt_across_maintainers_and_probe_paths_filtered(tmp_path: Path) -> None:
    """Regression test:
    1. User-global skill (~/.agents/skills/popo-doc/SKILL.md) tagged with ~/ by trace_extractor,
       and legacy unprefixed .agents/skills/popo-doc/SKILL.md reported via global_anchors is
       NEVER flagged stale even if a project maintainer without that personal skill reports missing.
    2. Speculative probes (code/AGENTS.md, docs/AGENTS.md, docs/战斗框架md/AGENTS.md) in a real
       populated workspace are NOT captured as skills_and_rules_read and NEVER truncated to md/AGENTS.md.
    3. Desktop team_methods_check_anchors scopes checks strictly to matching project_id workspaces.
    """
    from shared_context.plugin.desktop_api import DesktopControlApi
    from shared_context.plugin.playbooks.engine import check_playbook_local_availability

    bare_a = tmp_path / "origin_a.git"
    bare_a.mkdir()
    _git(bare_a, "init", "--bare")
    ws_a = _init_git_repo(
        tmp_path / "qz_luaworkspace",
        origin_url=str(bare_a),
        files={
            "AGENTS.md": "# root rules\n",
            ".agents/rules/lua-ui-low-gc.mdc": "# lua ui rule\n",
            "docs/战斗框架md/README.md": "# combat framework\n",
        },
    )
    _git(ws_a, "push", "-u", "origin", "main")

    bare_b = tmp_path / "origin_b.git"
    bare_b.mkdir()
    _git(bare_b, "init", "--bare")
    ws_b = _init_git_repo(
        tmp_path / "unrelated_repo",
        origin_url=str(bare_b),
        files={"README.md": "# other project\n"},
    )
    _git(ws_b, "push", "-u", "origin", "main")

    author_home = tmp_path / "author_home"
    popo_skill = author_home / ".agents" / "skills" / "popo-doc" / "SKILL.md"
    popo_skill.parent.mkdir(parents=True, exist_ok=True)
    popo_skill.write_text("# popo-doc\n", encoding="utf-8")

    maintainer_home = tmp_path / "maintainer_home"
    maintainer_home.mkdir()

    # 1. trace_extractor keeps real repo rule + tags user-global skill with ~/,
    #    and drops speculative probes (code/AGENTS.md, docs/AGENTS.md, docs/战斗框架md/AGENTS.md)
    jsonl = tmp_path / "session.jsonl"
    records = [
        {"type": "message", "role": "user", "content": "对齐局内功能方案，不要跳过规则检查"},
        {
            "type": "tool_use",
            "name": "read_file",
            "input": {"path": str(popo_skill)},
        },
        {
            "type": "tool_use",
            "name": "read_file",
            "input": {"path": str(ws_a / ".agents/rules/lua-ui-low-gc.mdc")},
        },
        {
            "type": "tool_use",
            "name": "run_command",
            "input": {
                "command": (
                    "Test-Path code/AGENTS.md; Test-Path docs/AGENTS.md; "
                    "Get-Content docs/战斗框架md/AGENTS.md"
                )
            },
        },
    ]
    jsonl.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records), encoding="utf-8")
    trace = extract_trace_from_jsonl(
        jsonl,
        agent_name="codex",
        workspace_id="qz_luaworkspace",
        project_id="qz_luaworkspace",
        workspace_root=ws_a,
        user_home=author_home,
    )
    assert trace is not None
    assert "~/.agents/skills/popo-doc/SKILL.md" in trace.skills_and_rules_read
    assert ".agents/rules/lua-ui-low-gc.mdc" in trace.skills_and_rules_read
    assert "code/AGENTS.md" not in trace.skills_and_rules_read
    assert "docs/AGENTS.md" not in trace.skills_and_rules_read
    assert "md/AGENTS.md" not in trace.skills_and_rules_read
    assert "docs/战斗框架md/AGENTS.md" not in trace.skills_and_rules_read

    # Local availability helper recognizes ~/ user-global refs cleanly
    avail = check_playbook_local_availability(
        {"skills_used": ["~/.agents/skills/popo-doc/SKILL.md", ".agents/rules/lua-ui-low-gc.mdc"]},
        workspace_root=ws_a,
        user_home=author_home,
    )
    assert avail["all_available_locally"] is True
    assert {"ref": "~/.agents/skills/popo-doc/SKILL.md", "location": "user_global"} in avail["available_locally"]

    # 2. Legacy unprefixed .agents/skills/popo-doc/SKILL.md: author reports global_anchors,
    #    maintainer without popo-doc reports missing -> central MUST NOT mark stale!
    legacy_pb = {
        "id": "pb_legacy_global",
        "project_id": "qz_luaworkspace",
        "kind": "workflow",
        "title": "局内功能开发流",
        "summary": "含个人全局 Skill",
        "skills_used": [
            ".agents/rules/lua-ui-low-gc.mdc",
            ".agents/skills/popo-doc/SKILL.md",
            "~/.agents/skills/popo-doc/SKILL.md",
        ],
        "body": "## 步骤\n1. 查文档。\n",
    }
    ev_author = evaluate_playbooks_anchor_health(ws_a, [legacy_pb], user_home=author_home)
    ev_maint = evaluate_playbooks_anchor_health(ws_a, [legacy_pb], user_home=maintainer_home)
    assert ev_author["reports"][0]["global_anchors"] == [".agents/skills/popo-doc/SKILL.md"]
    assert ev_author["reports"][0]["missing_anchors"] == []
    assert ev_maint["reports"][0]["missing_anchors"] == [".agents/skills/popo-doc/SKILL.md"]

    scopes = _MemScopes({"gz0001": {"qz_luaworkspace"}, "gz0003": {"qz_luaworkspace"}})
    svc = CentralPlaybooksService(tmp_path / "central_global_exempt", scope_directory=scopes)
    author_p = AuthenticatedPrincipal(team_id="team-1", user_id="gz0001", endpoint_id="ep1", roles=("member",))
    maint_p = AuthenticatedPrincipal(team_id="team-1", user_id="gz0003", endpoint_id="ep3", roles=("member",))
    svc.route_permissions.set_enabled(author_p, True)
    up = svc.upsert(author_p, legacy_pb)
    pb_id = up["playbook_id"]

    # Maintainer reports missing first, author reports global_anchors -> stale_anchors MUST be []!
    svc.report_anchor_health(
        maint_p,
        [{**ev_maint["reports"][0], "playbook_id": pb_id}],
        maintainer_project_ids={"qz_luaworkspace"},
    )
    svc.report_anchor_health(
        author_p,
        [{**ev_author["reports"][0], "playbook_id": pb_id}],
        maintainer_project_ids=set(),
    )
    assert svc.read(author_p, pb_id)["playbook"]["stale_anchors"] == []

    # 3. DesktopControlApi.team_methods_check_anchors must NOT scan unrelated project workspace ws_b!
    from shared_context.contracts.models import WorkspaceRecord

    sc = LocalSidecar(tmp_path / "sc_home", tmp_path / "sc_team")
    sc.state.register_identity("gz0001", display_name="张永安")
    sc.state.upsert_workspace(
        WorkspaceRecord(
            workspace_id="qz_luaworkspace",
            root_path=str(ws_a),
            display_name="qz_luaworkspace",
            enabled=True,
        )
    )
    sc.state.upsert_workspace(
        WorkspaceRecord(
            workspace_id="unrelated_repo",
            root_path=str(ws_b),
            display_name="unrelated_repo",
            enabled=True,
        )
    )
    api = DesktopControlApi(sc)
    submitted_payloads: list[dict[str, Any]] = []

    def fake_broker_call(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/playbooks/list":
            return {"status": "ok", "playbooks": [{**legacy_pb, "id": pb_id}]}
        if path == "/playbooks/anchor-health":
            submitted_payloads.append(payload)
            return {"status": "ok", "confirmed_stale_playbooks": 0}
        return {"status": "ok"}

    api._broker_caller = lambda: fake_broker_call  # type: ignore[method-assign]
    res = api.team_methods_check_anchors({"project_id": "qz_luaworkspace"})
    assert res["status"] == "ok"
    assert [w["workspace_id"] for w in res["scanned_workspaces"]] == ["qz_luaworkspace"]
    assert len(submitted_payloads) == 1
    rep0 = submitted_payloads[0]["reports"][0]
    assert ".agents/rules/lua-ui-low-gc.mdc" in rep0["present_anchors"]
    assert ".agents/rules/lua-ui-low-gc.mdc" not in rep0["missing_anchors"]


