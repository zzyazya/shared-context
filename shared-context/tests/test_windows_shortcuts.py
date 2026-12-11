from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
WINDOWS_SCRIPTS = ROOT / "scripts" / "windows"


def test_windows_bat_shortcuts_target_existing_powershell_entry() -> None:
    wrappers = sorted(WINDOWS_SCRIPTS.glob("*.bat"))
    assert wrappers
    for wrapper in wrappers:
        text = wrapper.read_text(encoding="utf-8")
        target = re.search(r'-File\s+"%~dp0([^\"]+\.ps1)"', text)
        assert target is not None, wrapper.name
        assert (WINDOWS_SCRIPTS / target.group(1)).is_file(), wrapper.name
        assert "exit /b %EXIT_CODE%" in text


@pytest.mark.skipif(os.name != "nt", reason="Windows shortcut contract")
def test_windows_powershell_shortcuts_call_current_cli_contract(
    tmp_path: Path,
) -> None:
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "python.cmd").write_text(
        "@echo off\r\n"
        ">>\"%SHARED_CONTEXT_SHORTCUT_LOG%\" echo %*\r\n"
        "exit /b 0\r\n",
        encoding="utf-8",
    )
    log = tmp_path / "calls.log"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = os.environ.copy()
    env["PATH"] = str(shim) + os.pathsep + env.get("PATH", "")
    env["SHARED_CONTEXT_SHORTCUT_LOG"] = str(log)
    isolated_home = tmp_path / "shared-context-home"
    isolated_team_home = tmp_path / "shared-context-team-home"
    isolated_home.mkdir()
    (isolated_home / "config.json").write_text(
        json.dumps({"central": {"url": "http://remote.shared-context.invalid:8766"}}),
        encoding="utf-8",
    )
    env["SHARED_CONTEXT_HOME"] = str(isolated_home)
    env["SHARED_CONTEXT_TEAM_HOME"] = str(isolated_team_home)
    env["SHARED_CONTEXT_BROKER_URL"] = "http://remote.shared-context.invalid:8766"

    def run(script: str, *arguments: str) -> list[str]:
        log.unlink(missing_ok=True)
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(WINDOWS_SCRIPTS / script),
                *arguments,
            ],
            cwd=ROOT,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return [line.strip() for line in log.read_text(encoding="utf-8").splitlines()]

    status = run("check_status.ps1", "-WorkspacePath", str(workspace))
    assert any("-m shared_context.cli service status all" in line for line in status)
    assert any("-m shared_context.cli doctor --workspace-path" in line for line in status)

    enable = run(
        "enable_workspace.ps1",
        "-WorkspacePath",
        str(workspace),
        "-UserId",
        "gz1270",
    )
    assert any(
        "-m shared_context.cli setup --workspace-path" in line
        and "--user-id gz1270 --confirmed-by-user" in line
        for line in enable
    )

    reset_local = run("reset_local_state.ps1", "-Yes")
    assert reset_local == ["-m shared_context.cli dev reset --yes"]

    reset_all = run(
        "reset_all.ps1",
        "-Yes",
        "-WorkspacePath",
        str(workspace),
    )
    assert any(
        "-m shared_context.cli --home" in line
        and "--team-home" in line
        and "dev reset --yes" in line
        and "--remove-mcp" in line
        and "--workspace-path" in line
        for line in reset_all
    )

    install = run(
        "install_or_update.ps1",
        "-Target",
        "all",
        "-WorkspacePath",
        str(workspace),
    )
    assert any(
        "-m pip install" in line and "-e ." in line
        for line in install
    )
    assert any(
        "import importlib.util" in line
        and "orjson" in line
        and "shared_context" in line
        for line in install
    )
    config_init = next(
        line
        for line in install
        if "-m shared_context.cli --home" in line
        and "config init" in line
        and "--overwrite" in line
    )
    mcp_install = next(
        line
        for line in install
        if "-m shared_context.cli --home" in line
        and "mcp install --target all" in line
    )
    for command in (config_init, mcp_install):
        assert f"--home {isolated_home}" in command
        assert f"--team-home {isolated_team_home}" in command
    clean_cutover = next(
        line
        for line in install
        if "-m shared_context.cli --home" in line
        and "dev clean-cutover --yes" in line
    )
    assert f"--home {isolated_home}" in clean_cutover
    assert f"--team-home {isolated_team_home}" in clean_cutover
    assert "--allow-central-reset" not in clean_cutover
    assert not any("dev check-central-schema" in line for line in install)
    health = next(
        line
        for line in install
        if "-m shared_context.cli --home" in line and line.endswith(" health")
    )
    assert f"--home {isolated_home}" in health
    assert f"--team-home {isolated_team_home}" in health
    stop_sidecar = next(
        index
        for index, line in enumerate(install)
        if "-m shared_context.cli service stop sidecar" in line
    )
    stop_broker = next(
        index
        for index, line in enumerate(install)
        if "-m shared_context.cli service stop broker" in line
    )
    install_package = next(
        index
        for index, line in enumerate(install)
        if "-m pip install" in line and "-e ." in line
    )
    start_sidecar = next(
        index
        for index, line in enumerate(install)
        if "-m shared_context.cli service start sidecar" in line
    )
    clean_cutover_index = install.index(clean_cutover)
    assert (
        install_package
        < min(stop_sidecar, stop_broker)
        <= max(stop_sidecar, stop_broker)
        < clean_cutover_index
        < install.index(config_init)
        < install.index(mcp_install)
        < start_sidecar
    )
    assert not any(" dev reset " in f" {line} " for line in install)

    start = run("start_services.ps1", "-Mode", "auto")
    assert any(
        "-m shared_context.cli service start sidecar" in line
        and "--host 127.0.0.1" in line
        for line in start
    )
    assert any("-m shared_context.cli service status all" in line for line in start)

    stop = run("stop_services.ps1", "-Mode", "auto")
    assert any("-m shared_context.cli service stop sidecar" in line for line in stop)
    assert any("-m shared_context.cli service status all" in line for line in stop)


@pytest.mark.skipif(os.name != "nt", reason="Windows shortcut contract")
def test_install_stops_immediately_when_dependency_install_fails(
    tmp_path: Path,
) -> None:
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "python.cmd").write_text(
        "@echo off\r\n"
        ">>\"%SHARED_CONTEXT_SHORTCUT_LOG%\" echo %*\r\n"
        "echo %* | %SystemRoot%\\System32\\findstr.exe /C:\"-m pip install\" >nul\r\n"
        "if not errorlevel 1 exit /b 23\r\n"
        "exit /b 0\r\n",
        encoding="utf-8",
    )
    log = tmp_path / "calls.log"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    team_home = tmp_path / "team"
    home.mkdir()
    (home / "config.json").write_text(
        json.dumps(
            {
                "central": {
                    "url": "http://remote.shared-context.invalid:8766"
                }
            }
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PATH"] = str(shim) + os.pathsep + env.get("PATH", "")
    env["SHARED_CONTEXT_SHORTCUT_LOG"] = str(log)
    env["SHARED_CONTEXT_HOME"] = str(home)
    env["SHARED_CONTEXT_TEAM_HOME"] = str(team_home)
    env["SHARED_CONTEXT_BROKER_URL"] = (
        "http://remote.shared-context.invalid:8766"
    )

    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(WINDOWS_SCRIPTS / "install_or_update.ps1"),
            "-WorkspacePath",
            str(workspace),
        ],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode != 0
    assert "Unable to install shared-context" in (
        result.stdout + result.stderr
    )
    calls = log.read_text(encoding="utf-8").splitlines()
    assert any("-m pip install" in line for line in calls)
    assert not any("service stop" in line for line in calls)
    assert not any(
        "shared_context.cli" in line and "config init" in line
        for line in calls
    )


def _write_reset_fixture(
    tmp_path: Path,
    *,
    central_url: str,
    record_port: int | None,
    record_home: Path | None = None,
    record_team_home: Path | None = None,
) -> tuple[Path, Path, Path, dict[str, str], Path]:
    home = tmp_path / "state-home"
    team_home = tmp_path / "central-team-home"
    workspace = tmp_path / "workspace"
    shim = tmp_path / "shim"
    home.mkdir()
    team_home.mkdir()
    workspace.mkdir()
    shim.mkdir()
    (home / "config.json").write_text(
        json.dumps({"central": {"url": central_url}}),
        encoding="utf-8",
    )
    if record_port is not None:
        record_path = home / "runtime" / "services" / "broker.json"
        record_path.parent.mkdir(parents=True)
        record_path.write_text(
            json.dumps(
                {
                    "mode": "broker",
                    "port": record_port,
                    "home": str(record_home or home),
                    "team_home": str(record_team_home or team_home),
                }
            ),
            encoding="utf-8",
        )
    log = tmp_path / "calls.log"
    (shim / "python.cmd").write_text(
        "@echo off\r\n"
        ">>\"%SHARED_CONTEXT_SHORTCUT_LOG%\" echo %*\r\n"
        "exit /b 0\r\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PATH"] = str(shim) + os.pathsep + env.get("PATH", "")
    env["SHARED_CONTEXT_SHORTCUT_LOG"] = str(log)
    env["SHARED_CONTEXT_HOME"] = str(home)
    env["SHARED_CONTEXT_TEAM_HOME"] = str(team_home)
    env["SHARED_CONTEXT_BROKER_URL"] = central_url
    return home, team_home, workspace, env, log


@pytest.mark.skipif(os.name != "nt", reason="Windows install clean-cutover contract")
def test_install_separates_read_only_central_check_from_local_cutover(
    tmp_path: Path,
) -> None:
    home, team_home, workspace, env, log = _write_reset_fixture(
        tmp_path,
        central_url="http://127.0.0.1:8766",
        record_port=None,
    )

    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(WINDOWS_SCRIPTS / "install_or_update.ps1"),
            "-WorkspacePath",
            str(workspace),
        ],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    calls = [
        line.strip() for line in log.read_text(encoding="utf-8").splitlines()
    ]
    central_check = next(
        line for line in calls if "dev check-central-schema" in line
    )
    clean_cutover = next(
        line for line in calls if "dev clean-cutover --yes" in line
    )
    for command in (central_check, clean_cutover):
        assert f"--home {home}" in command
        assert f"--team-home {team_home}" in command
        assert "--allow-central-reset" not in command
    stop_indices = [
        index
        for index, line in enumerate(calls)
        if "service stop sidecar" in line or "service stop broker" in line
    ]
    assert calls.index(central_check) < min(stop_indices)
    assert max(stop_indices) < calls.index(clean_cutover)
    assert (
        "Central schema check: local Broker http://127.0.0.1:8766"
        in completed.stdout
    )
    assert "Central data will be preserved" in completed.stdout


@pytest.mark.skipif(os.name != "nt", reason="Windows install clean-cutover contract")
def test_install_central_schema_failure_preserves_agent_config_and_services(
    tmp_path: Path,
) -> None:
    _home, _team_home, workspace, env, log = _write_reset_fixture(
        tmp_path,
        central_url="http://127.0.0.1:8766",
        record_port=None,
    )
    shim_python = tmp_path / "shim" / "python.cmd"
    shim_python.write_text(
        "@echo off\r\n"
        ">>\"%SHARED_CONTEXT_SHORTCUT_LOG%\" echo %*\r\n"
        "echo %* | %SystemRoot%\\System32\\findstr.exe /C:\"dev check-central-schema\" >nul\r\n"
        "if not errorlevel 1 exit /b 42\r\n"
        "exit /b 0\r\n",
        encoding="utf-8",
    )

    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(WINDOWS_SCRIPTS / "install_or_update.ps1"),
            "-WorkspacePath",
            str(workspace),
        ],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    calls = [
        line.strip() for line in log.read_text(encoding="utf-8").splitlines()
    ]
    assert completed.returncode != 0
    assert any("-m pip install" in line for line in calls)
    assert any("dev check-central-schema" in line for line in calls)
    assert not any("dev clean-cutover" in line for line in calls)
    assert not any("service stop" in line for line in calls)
    assert not any("config init" in line for line in calls)
    assert not any("mcp install" in line for line in calls)
    assert not any("service start" in line for line in calls)
    assert not any(line.endswith(" health") for line in calls)


@pytest.mark.skipif(os.name != "nt", reason="Windows install clean-cutover contract")
def test_install_refuses_local_central_check_when_configured_port_differs(
    tmp_path: Path,
) -> None:
    _home, _team_home, workspace, env, log = _write_reset_fixture(
        tmp_path,
        central_url="http://127.0.0.1:18766",
        record_port=None,
    )

    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(WINDOWS_SCRIPTS / "install_or_update.ps1"),
            "-WorkspacePath",
            str(workspace),
        ],
        cwd=ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    calls = [
        line.strip() for line in log.read_text(encoding="utf-8").splitlines()
    ]
    assert completed.returncode != 0
    assert "Refuse central schema check" in (
        completed.stdout + completed.stderr
    )
    assert not any("dev check-central-schema" in line for line in calls)
    assert not any("dev clean-cutover" in line for line in calls)
    assert not any("service start broker" in line for line in calls)


def _run_reset_all(
    workspace: Path,
    env: dict[str, str],
    log: Path,
    *arguments: str,
) -> tuple[str, list[str]]:
    log.unlink(missing_ok=True)
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(WINDOWS_SCRIPTS / "reset_all.ps1"),
            "-WorkspacePath",
            str(workspace),
            *arguments,
        ],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    calls = (
        [line.strip() for line in log.read_text(encoding="utf-8").splitlines()]
        if log.exists()
        else []
    )
    return completed.stdout, calls


@pytest.mark.skipif(os.name != "nt", reason="Windows reset safety contract")
def test_reset_all_remote_url_is_local_only_even_with_matching_record(
    tmp_path: Path,
) -> None:
    home, team_home, workspace, env, log = _write_reset_fixture(
        tmp_path,
        central_url="http://remote.shared-context.invalid:18766",
        record_port=18766,
    )

    output, calls = _run_reset_all(workspace, env, log, "-Yes")

    assert "Reset mode: LOCAL-ONLY" in output
    assert "central_url_not_local_interface" in output
    assert f"Do NOT delete the team home: {team_home}" in output
    assert "Restart every currently open Agent app" in output
    assert len(calls) == 1
    call = calls[0]
    assert f"--home {home}" in call
    assert f"--team-home {team_home}" in call
    assert "dev reset --yes --remove-mcp --clear-workspaces" in call
    assert "--all" not in call
    assert "--allow-central-reset" not in call


@pytest.mark.skipif(os.name != "nt", reason="Windows reset safety contract")
def test_reset_all_local_url_requires_exact_broker_record_targets(
    tmp_path: Path,
) -> None:
    wrong_team_home = tmp_path / "different-team-home"
    home, team_home, workspace, env, log = _write_reset_fixture(
        tmp_path,
        central_url="http://127.0.0.1:18766",
        record_port=18766,
        record_team_home=wrong_team_home,
    )

    output, calls = _run_reset_all(workspace, env, log, "-Yes")

    assert "Reset mode: LOCAL-ONLY" in output
    assert "local_broker_record_team_home_mismatch" in output
    assert len(calls) == 1
    assert f"--home {home}" in calls[0]
    assert f"--team-home {team_home}" in calls[0]
    assert "--clear-workspaces" in calls[0]
    assert "--all" not in calls[0]


@pytest.mark.skipif(os.name != "nt", reason="Windows reset safety contract")
def test_reset_all_local_exact_broker_record_allows_central_reset(
    tmp_path: Path,
) -> None:
    home, team_home, workspace, env, log = _write_reset_fixture(
        tmp_path,
        central_url="http://127.0.0.1:18766",
        record_port=18766,
    )

    output, calls = _run_reset_all(workspace, env, log, "-Yes")

    assert "Reset mode: LOCAL-CENTRAL" in output
    assert "local_broker_record_exact_match" in output
    assert f"Delete the proven central team home exactly: {team_home}" in output
    assert len(calls) == 1
    call = calls[0]
    assert f"--home {home}" in call
    assert f"--team-home {team_home}" in call
    assert "--all" in call
    assert "--allow-central-reset" in call
    assert "--clear-workspaces" in call


@pytest.mark.skipif(os.name != "nt", reason="Windows reset safety contract")
def test_reset_all_explicit_state_home_overrides_process_environment(
    tmp_path: Path,
) -> None:
    home, team_home, workspace, env, log = _write_reset_fixture(
        tmp_path,
        central_url="http://127.0.0.1:18766",
        record_port=18766,
    )
    env["SHARED_CONTEXT_HOME"] = str(tmp_path / "other-state-home")
    env["SHARED_CONTEXT_TEAM_HOME"] = str(tmp_path / "other-team-home")

    output, calls = _run_reset_all(
        workspace,
        env,
        log,
        "-StateHome",
        str(home),
        "-TeamHome",
        str(team_home),
        "-Yes",
    )

    assert "Reset mode: LOCAL-CENTRAL" in output
    assert "local_broker_record_exact_match" in output
    assert len(calls) == 1
    assert f"--home {home}" in calls[0]
    assert f"--team-home {team_home}" in calls[0]
    assert "--all" in calls[0]
    assert "--allow-central-reset" in calls[0]


@pytest.mark.skipif(os.name != "nt", reason="Windows reset safety contract")
def test_reset_all_preview_shows_exact_plan_without_invoking_cli_or_changing_files(
    tmp_path: Path,
) -> None:
    home, team_home, workspace, env, log = _write_reset_fixture(
        tmp_path,
        central_url="http://127.0.0.1:18766",
        record_port=18766,
    )
    local_marker = home / "runtime" / "local-marker.txt"
    central_marker = team_home / "central-marker.txt"
    registered_workspace = tmp_path / "registered-workspace"
    registered_workspace.mkdir()
    (home / "workspaces.json").write_text(
        json.dumps(
            {
                "workspaces": [
                    {"workspace_id": "explicit", "root_path": str(workspace)},
                    {"workspace_id": "registered", "root_path": str(registered_workspace)},
                    {"workspace_id": "duplicate", "root_path": str(workspace)},
                ]
            }
        ),
        encoding="utf-8",
    )
    local_marker.write_text("local", encoding="utf-8")
    central_marker.write_text("central", encoding="utf-8")

    output, calls = _run_reset_all(workspace, env, log, "-Preview")

    assert "Reset mode: LOCAL-CENTRAL" in output
    assert f"Local home: {home}" in output
    assert f"Team home: {team_home}" in output
    assert "Workspace registry: registered_workspaces_loaded" in output
    assert "Cleared: every enabled workspace registration" in output
    assert output.count(str(workspace)) >= 1
    assert str(registered_workspace) in output
    assert "Preview only: no service, state, MCP, or Hook change was performed." in output
    assert calls == []
    assert local_marker.read_text(encoding="utf-8") == "local"
    assert central_marker.read_text(encoding="utf-8") == "central"


@pytest.mark.skipif(os.name != "nt", reason="Windows reset safety contract")
def test_reset_all_preview_malformed_workspace_registry_uses_only_explicit_root(
    tmp_path: Path,
) -> None:
    home, _team_home, workspace, env, log = _write_reset_fixture(
        tmp_path,
        central_url="http://remote.shared-context.invalid:18766",
        record_port=None,
    )
    ignored_workspace = tmp_path / "ignored-workspace"
    ignored_workspace.mkdir()
    (home / "workspaces.json").write_text(
        json.dumps(
            {
                "workspaces": [
                    {"workspace_id": "ignored", "root_path": str(ignored_workspace)},
                    {"workspace_id": "invalid", "root_path": "relative-workspace"},
                ]
            }
        ),
        encoding="utf-8",
    )

    output, calls = _run_reset_all(workspace, env, log, "-Preview")

    assert "Workspace registry: fallback_explicit_only" in output
    assert "MCP cleanup is limited to the explicit workspace" in output
    assert str(workspace) in output
    assert str(ignored_workspace) not in output
    assert calls == []
