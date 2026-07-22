from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from shared_context import cli
from shared_context import service_manager
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import JsonStore
from shared_context.service_manager import service_record_path, service_status


def test_service_status_does_not_import_sidecar_or_orjson(
    tmp_path: Path,
) -> None:
    source_root = Path(__file__).resolve().parents[1] / "src"
    code = (
        "import builtins,sys;"
        "real_import=builtins.__import__;"
        "builtins.__import__=lambda name,*a,**k: "
        "(_ for _ in ()).throw(ModuleNotFoundError('blocked orjson')) "
        "if name == 'orjson' else real_import(name,*a,**k);"
        "from shared_context.cli import main;"
        "raise SystemExit(main(sys.argv[1:]))"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(source_root)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            code,
            "--home",
            str(tmp_path / "home"),
            "--team-home",
            str(tmp_path / "team"),
            "service",
            "status",
            "all",
        ],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "ok"


def test_infrastructure_cli_commands_do_not_open_route_databases(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"

    def forbidden_sidecar(*_args, **_kwargs):
        raise AssertionError("infrastructure_command_initialized_local_sidecar")

    monkeypatch.setattr(cli, "LocalSidecar", forbidden_sidecar)
    prefix = ["--home", str(home), "--team-home", str(team)]

    assert cli.main([*prefix, "service", "status", "all"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"

    assert cli.main([*prefix, "config", "llm-budget", "unlimited"]) == 0
    budget = json.loads(capsys.readouterr().out)
    assert budget["llm_budget"]["enabled"] is False
    assert budget["llm_budget"]["mode"] == "unlimited"

    assert cli.main([*prefix, "mcp", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"


def test_service_status_redacts_legacy_plaintext_command_tokens(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    record_path = service_record_path(paths, "broker")
    JsonStore(paths).write_json(
        record_path,
        {
            "mode": "broker",
            "pid": 0,
            "command": [
                "python",
                "-m",
                "shared_context.cli",
                "serve",
                "broker",
                "--token",
                "plain-secret",
            ],
            "token": "legacy-plain-secret",
        },
    )

    result = service_status("broker", paths.root, paths.team_root)

    serialized = json.dumps(result, ensure_ascii=False)
    assert "plain-secret" not in serialized
    assert "legacy-plain-secret" not in serialized
    assert result["record"]["command"][-1] == "<redacted>"


def test_route_schema_cutover_returns_low_mind_reset_instruction(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    def stale_sidecar(*_args, **_kwargs):
        raise RuntimeError("user_distillation_schema_mismatch:12:13")

    monkeypatch.setattr(cli, "LocalSidecar", stale_sidecar)
    exit_code = cli.main(
        [
            "--home",
            str(tmp_path / "home"),
            "--team-home",
            str(tmp_path / "team"),
            "health",
        ]
    )
    result = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert result["status"] == "reset_required"
    assert result["action"] == "ctx dev reset --yes"
    assert "identity" in result["preserves"]
    assert "business_workspace_files" in result["preserves"]


def test_route_schema_reset_required_returns_same_low_mind_instruction(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    def stale_sidecar(*_args, **_kwargs):
        raise RuntimeError("endpoint_llm_budget_schema_reset_required")

    monkeypatch.setattr(cli, "LocalSidecar", stale_sidecar)
    exit_code = cli.main(
        [
            "--home",
            str(tmp_path / "home"),
            "--team-home",
            str(tmp_path / "team"),
            "doctor",
        ]
    )
    result = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert result["status"] == "reset_required"
    assert result["reason"] == "endpoint_llm_budget_schema_reset_required"
    assert result["action"] == "ctx dev reset --yes"
    assert "identity" in result["preserves"]
    assert "business_workspace_files" in result["preserves"]


def test_background_service_token_is_not_put_in_command_or_record(
    tmp_path: Path,
    monkeypatch,
) -> None:
    captured: dict[str, object] = {}

    class Process:
        pid = 424242

    def popen(command, **kwargs):
        captured["command"] = list(command)
        captured["env"] = dict(kwargs["env"])
        return Process()

    monkeypatch.setattr(service_manager.subprocess, "Popen", popen)
    monkeypatch.setattr(service_manager, "port_available", lambda *_args: True)
    monkeypatch.setattr(
        service_manager,
        "wait_for_service_ready",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(service_manager, "process_alive", lambda _pid: False)
    home = tmp_path / "home"
    team = tmp_path / "team"

    result = service_manager.start_service(
        "broker",
        token="background-secret",
        home=home,
        team_home=team,
    )

    assert result["status"] == "started"
    assert "background-secret" not in captured["command"]
    assert captured["env"]["SHARED_CONTEXT_SERVICE_TOKEN"] == (
        "background-secret"
    )
    record = JsonStore(ContextPaths(home, team)).read_json(
        service_record_path(ContextPaths(home, team), "broker"),
        {},
    )
    assert "background-secret" not in json.dumps(record)
    assert record["token_configured"] is True
    assert record["launch_contract"] == service_manager.expected_service_contract(
        "broker"
    )
