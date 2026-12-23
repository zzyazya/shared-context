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


def test_cli_serve_always_closes_the_actual_server(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from shared_context.plugin import http_server

    class FakeServer:
        def __init__(self) -> None:
            self.served = False
            self.closed = False

        def serve_forever(self) -> None:
            self.served = True

        def server_close(self) -> None:
            self.closed = True

    server = FakeServer()
    monkeypatch.setattr(
        http_server,
        "make_sidecar_server",
        lambda *_args, **_kwargs: server,
    )

    exit_code = cli.main(
        [
            "--home",
            str(tmp_path / "home"),
            "--team-home",
            str(tmp_path / "team"),
            "serve",
            "sidecar",
            "--port",
            "0",
        ]
    )
    output = capsys.readouterr().out

    assert exit_code == 0
    assert '"status": "stopped"' in output
    assert server.served is True
    assert server.closed is True


def test_cli_serve_sidecar_binds_member_env_to_process(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from shared_context.plugin import http_server

    home = tmp_path / "home"
    team = tmp_path / "team"
    home.mkdir(parents=True)
    (home / "member.env").write_text(
        "\n".join(
            [
                "SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL=codex_cli",
                "SHARED_CONTEXT_PLUGIN_LLM_CLI_MODEL=unit-test-model",
                "SHARED_CONTEXT_PLUGIN_LLM_ENABLED=auto",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    captured: dict[str, str] = {}

    class FakeServer:
        def serve_forever(self) -> None:
            return None

        def server_close(self) -> None:
            return None

    def fake_make_sidecar_server(*_args, **_kwargs):
        from shared_context.plugin.plugin_llm import load_plugin_llm_config

        captured.update(
            {
                "home": os.environ["SHARED_CONTEXT_HOME"],
                "team_home": os.environ["SHARED_CONTEXT_TEAM_HOME"],
                "autoload": os.environ["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"],
                "managed_env": os.environ["SHARED_CONTEXT_MANAGED_ENV_FILE"],
                "env_file": os.environ["SHARED_CONTEXT_ENV_FILE"],
                "protocol": load_plugin_llm_config().api_protocol,
            }
        )
        return FakeServer()

    monkeypatch.setattr(
        http_server,
        "make_sidecar_server",
        fake_make_sidecar_server,
    )

    assert (
        cli.main(
            [
                "--home",
                str(home),
                "--team-home",
                str(team),
                "serve",
                "sidecar",
                "--port",
                "0",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert captured == {
        "home": str(home.resolve()),
        "team_home": str(team.resolve()),
        "autoload": "0",
        "managed_env": str((home / "member.env").resolve()),
        "env_file": str((home / "member.env").resolve()),
        "protocol": "codex_cli",
    }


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


def test_reset_refuses_to_delete_state_when_stop_is_unverified(
    tmp_path: Path,
    monkeypatch,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    marker = paths.runtime / "must-survive.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("live service still owns this state", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(
        cli,
        "stop_service",
        lambda *_args, **_kwargs: {
            "status": "unverified",
            "mode": "sidecar",
            "record_retained": True,
        },
    )

    result = cli.reset_dev_state(
        paths,
        remove_central=False,
        remove_mcp=False,
        clear_workspaces=False,
        workspace_path=workspace,
    )

    assert result["status"] == "safety_error"
    assert result["reason"] == "service_stop_not_verified_before_reset"
    assert result["removed_paths"] == []
    assert marker.read_text(encoding="utf-8") == (
        "live service still owns this state"
    )


def test_service_stop_unverified_exits_nonzero_for_shell_wrappers(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setattr(
        cli,
        "stop_service",
        lambda *_args, **_kwargs: {
            "status": "unverified",
            "mode": "sidecar",
            "reason": "service_runtime_identity_unverified",
            "record_retained": True,
        },
    )

    exit_code = cli.main(
        [
            "--home",
            str(tmp_path / "home"),
            "--team-home",
            str(tmp_path / "team"),
            "service",
            "stop",
            "sidecar",
        ]
    )
    result = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert result["status"] == "unverified"
