from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

import pytest

from shared_context.contracts.config import DEFAULT_CONFIG, load_local_config
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import JsonStore
from shared_context.member_install import apply_member_connection_defaults


OLD_URL = "http://10.1.2.3:8766"
NEW_URL = "http://context-host.example.test:8766"


def release_fixture(tmp_path):
    root = tmp_path / "release"
    root.mkdir()
    defaults = deepcopy(DEFAULT_CONFIG)
    defaults["central"] = {"enabled": True, "url": NEW_URL, "token": "test-team-secret"}
    (root / "shared-context.config.json").write_text(json.dumps(defaults), encoding="utf-8")
    release = {"managed_connection": {
        "schema": "shared_context_managed_connection.v1",
        "central_url": NEW_URL, "retired_urls": [OLD_URL],
    }}
    return root, release


@pytest.mark.parametrize("mode", ["new", "retired", "managed", "custom", "loopback", "disabled", "different_token"])
def test_managed_connection_update_is_bounded_and_preserves_personal_state(tmp_path, mode):
    root, release = release_fixture(tmp_path)
    paths = ContextPaths(tmp_path / "home")
    paths.root.mkdir()
    store = JsonStore(paths)
    if mode != "new":
        local = deepcopy(DEFAULT_CONFIG)
        local["central"] = {
            "enabled": mode != "disabled",
            "url": "http://127.0.0.1:8766" if mode == "loopback"
            else "http://custom.example.test:8766" if mode == "custom" else OLD_URL,
            "token": "private-token" if mode == "different_token" else "test-team-secret",
        }
        local["owner_endpoint"]["port"] = 18765
        store.write_json(paths.config, local)
    if mode == "managed":
        release["managed_connection"]["retired_urls"] = []
        store.write_json(paths.runtime / "member-connection.json", {
            "schema": "shared_context_member_connection_state.v1",
            "distribution_url": OLD_URL,
            "distribution_token_digest": hashlib.sha256(b"test-team-secret").hexdigest(),
        })
    protected = {
        "identity.json": b'{"user_id":"gz1001"}',
        "member.env": b"SHARED_CONTEXT_PLUGIN_LLM_API_KEY=personal-test-key\n",
        "workspaces.json": b'{"workspaces":[{"workspace_id":"keep"}]}',
        "policies.local.json": b'{"share_enabled":false}',
    }
    for name, content in protected.items():
        (paths.root / name).write_bytes(content)
    updated, result = apply_member_connection_defaults(paths, root, release)
    should_use_distribution = mode in {"new", "retired", "managed"}
    assert (updated["central"]["url"] == NEW_URL) is should_use_distribution
    assert result["status"] == ("migrated" if mode in {"retired", "managed"} else "preserved")
    assert load_local_config(paths) == updated
    if mode != "new":
        assert updated["owner_endpoint"]["port"] == 18765
    for name, content in protected.items():
        assert (paths.root / name).read_bytes() == content
    marker = (paths.runtime / "member-connection.json").read_text()
    assert "test-team-secret" not in marker and "personal-test-key" not in marker


def test_managed_connection_follows_later_distribution_changes(tmp_path):
    root, release = release_fixture(tmp_path)
    paths = ContextPaths(tmp_path / "home")
    apply_member_connection_defaults(paths, root, release)
    defaults = json.loads((root / "shared-context.config.json").read_text())
    defaults["central"]["url"] = "https://central-v2.example.test"
    defaults["central"]["token"] = "rotated-team-secret"
    (root / "shared-context.config.json").write_text(json.dumps(defaults))
    release["managed_connection"].update({
        "central_url": defaults["central"]["url"], "retired_urls": [],
    })
    updated, result = apply_member_connection_defaults(paths, root, release)
    assert result["status"] == "migrated"
    assert updated["central"] == defaults["central"]


def test_legacy_release_does_not_rewrite_existing_connection(tmp_path):
    root, _release = release_fixture(tmp_path)
    paths = ContextPaths(tmp_path / "home")
    store = JsonStore(paths)
    existing = deepcopy(DEFAULT_CONFIG)
    existing["central"] = {"enabled": True, "url": OLD_URL, "token": "test-team-secret"}
    store.write_json(paths.config, existing)
    updated, result = apply_member_connection_defaults(paths, root, {})
    assert updated["central"]["url"] == OLD_URL
    assert result["status"] == "unchanged"
    assert not (paths.runtime / "member-connection.json").exists()


def test_retired_distribution_credential_can_be_rotated_with_its_address(tmp_path):
    root, release = release_fixture(tmp_path)
    release["managed_connection"]["retired_token_digests"] = [
        hashlib.sha256(b"old-distributed-service-token").hexdigest()
    ]
    paths = ContextPaths(tmp_path / "home")
    local = deepcopy(DEFAULT_CONFIG)
    local["central"] = {"enabled": True, "url": OLD_URL, "token": "old-distributed-service-token"}
    JsonStore(paths).write_json(paths.config, local)
    updated, result = apply_member_connection_defaults(paths, root, release)
    assert result["status"] == "migrated"
    assert updated["central"] == {"enabled": True, "url": NEW_URL, "token": "test-team-secret"}


@pytest.mark.skipif(
    not (Path(__file__).parents[1] / "dist/shared-context-client/shared-context-client.exe").is_file(),
    reason="build the member distribution first",
)
def test_frozen_prepare_migrates_retired_url_without_resetting_member_settings(tmp_path):
    release = Path(__file__).parents[1] / "dist/shared-context-client"
    manifest = json.loads((release / "client-release.json").read_text(encoding="utf-8"))
    if not manifest.get("managed_connection", {}).get("retired_urls"):
        pytest.skip("requires a release with managed connection metadata")
    shipped = json.loads((release / "shared-context.config.json").read_text(encoding="utf-8"))
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    config = deepcopy(shipped)
    config["central"]["url"] = manifest["managed_connection"]["retired_urls"][0]
    config["owner_endpoint"].update({"host": "127.0.0.1", "advertise_host": "127.0.0.1"})
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        config["owner_endpoint"]["port"] = listener.getsockname()[1]
    JsonStore(paths).write_json(paths.config, config)
    member_env = paths.root / "member.env"
    protected = b"SHARED_CONTEXT_PLUGIN_LLM_API_KEY=local-key-kept\nSHARED_CONTEXT_PLUGIN_LLM_ENABLED=false\n"
    member_env.write_bytes(protected)
    launcher = tmp_path / "launcher.py"
    launcher.touch()
    executable = release / "shared-context-client.exe"
    environment = {**os.environ, "SHARED_CONTEXT_HOME": str(paths.root),
                   "SHARED_CONTEXT_TEAM_HOME": str(paths.team_root),
                   "SHARED_CONTEXT_AUTOLOAD_ENV_FILES": "0"}
    for name in ("SHARED_CONTEXT_ENV_FILE", "SHARED_CONTEXT_TEAM_ENV_FILE"):
        environment.pop(name, None)
    try:
        completed = subprocess.run([
            str(executable), "prepare", "--home", str(paths.root), "--team-home", str(paths.team_root),
            "--codex-home", str(tmp_path / "codex"), "--launcher-python", sys.executable,
            "--launcher", str(launcher),
        ], capture_output=True, text=True, encoding="utf-8", timeout=45, env=environment)
        assert completed.returncode == 0, completed.stderr
        result = json.loads(completed.stdout)
        assert result["status"] == "ok"
        assert result["connection"]["status"] == "migrated"
        assert load_local_config(paths)["central"]["url"] == shipped["central"]["url"]
        assert member_env.read_bytes() == protected
        assert not paths.identity.exists()
        assert not json.loads(paths.workspaces.read_text(encoding="utf-8"))["workspaces"]
    finally:
        subprocess.run([
            str(executable), "cli", "--home", str(paths.root), "--team-home", str(paths.team_root),
            "service", "stop", "sidecar",
        ], capture_output=True, text=True, encoding="utf-8", timeout=15, env=environment)
