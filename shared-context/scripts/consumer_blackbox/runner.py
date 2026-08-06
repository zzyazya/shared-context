from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shlex
import stat
import subprocess
import sys
import threading
import time
import tomllib
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit


PROFILE_SCHEMA = "consumer_blackbox_codex_profile.v1"
RUN_SCHEMA = "consumer_blackbox_app_server_run.v1"
TURN_CONFIRMATION = "send-isolated-ephemeral-model-turns"
PROFILE_MANIFEST = ".consumer-blackbox-profile.json"
MAX_TURNS = 8
MAX_PROMPT_BYTES = 128 * 1024

SAFE_CONSUMER_TOOLS = frozenset(
    {
        "assist_checkpoint_tool",
        "get_public_project_work_context_tool",
        "read_public_project_work_item_tool",
        "recommend_context_resources_tool",
        "list_context_resources_tool",
        "inspect_user_context_tool",
        "search_user_handbook_tool",
        "consume_user_handbook_tool",
        "read_user_handbook_card_tool",
        "resolve_user_handbook_step_components_tool",
        "resolve_design_artifact_member_tool",
        "inspect_context_resource_tool",
        "check_context_access_tool",
        "read_context_resource_tool",
        "get_context_pack_tool",
    }
)

_SAFE_ENV_NAMES = frozenset(
    {
        "ALL_PROXY",
        "APPDATA",
        "CODEX_CA_CERTIFICATE",
        "COMSPEC",
        "HOMEDRIVE",
        "HOMEPATH",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "LANG",
        "LC_ALL",
        "LOCALAPPDATA",
        "NO_PROXY",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PYTHONPATH",
        "SSL_CERT_FILE",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "WINDIR",
    }
)
_PROVIDER_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_TOOL_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_REDACTED_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "credential",
    "api_key",
    "apikey",
    "authorization",
)


class SafeRunnerError(RuntimeError):
    """A fail-closed safety or protocol error."""


@dataclass(frozen=True)
class ProfileSpec:
    codex_home: Path
    sqlite_home: Path
    protected_real_codex_home: Path
    workspace: Path
    runtime_home: Path
    hook_python: Path
    model: str
    provider_name: str
    provider_base_url: str
    preferred_auth_method: str = "apikey"


@dataclass(frozen=True)
class RunSpec:
    codex_command: tuple[str, ...]
    codex_home: Path
    sqlite_home: Path
    protected_real_codex_home: Path
    workspace: Path
    output_dir: Path
    prompts: tuple[Path, ...] = ()
    allow_model_turns: bool = False
    turn_confirmation: str = ""
    mcp_mode: str = "disabled"
    enabled_tools: tuple[str, ...] = ()
    timeout_seconds: float = 300.0


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest().upper()


def _sha256_text(value: str) -> str:
    return _sha256_bytes(value.encode("utf-8"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest().upper()


def _write_text_atomic(path: Path, value: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(value, encoding="utf-8", newline="\n")
    temporary.replace(path)


def _canonical(path: Path, *, must_exist: bool) -> Path:
    try:
        return path.expanduser().resolve(strict=must_exist)
    except OSError as exc:
        raise SafeRunnerError(f"path_resolution_failed:{path}:{exc}") from exc


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _paths_overlap(left: Path, right: Path) -> bool:
    return _is_within(left, right) or _is_within(right, left)


def _is_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    return bool(is_junction and is_junction(path))


def _assert_plain_root(path: Path, label: str) -> None:
    if path.exists() and _is_reparse(path):
        raise SafeRunnerError(f"{label}_must_not_be_symlink_or_junction:{path}")


def _assert_regular_unlinked_file(path: Path, label: str) -> None:
    if not path.exists():
        raise SafeRunnerError(f"{label}_missing:{path}")
    if _is_reparse(path):
        raise SafeRunnerError(f"{label}_must_not_be_linked:{path}")
    metadata = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(metadata.st_mode):
        raise SafeRunnerError(f"{label}_must_be_regular_file:{path}")
    if metadata.st_nlink != 1:
        raise SafeRunnerError(f"{label}_must_have_single_link:{path}")


def _assert_tree_has_no_links(root: Path, label: str) -> None:
    _assert_plain_root(root, label)
    for current, directories, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in (*directories, *files):
            candidate = base / name
            if _is_reparse(candidate):
                raise SafeRunnerError(f"{label}_contains_link:{candidate}")
            if candidate.is_file() and candidate.stat(follow_symlinks=False).st_nlink != 1:
                raise SafeRunnerError(f"{label}_contains_hardlink:{candidate}")


def _assert_workspace_layer_is_closed(workspace: Path) -> None:
    codex_layer = workspace / ".codex"
    hooks = codex_layer / "hooks.json"
    if hooks.exists():
        raise SafeRunnerError("workspace_hooks_not_allowed_in_blackbox_runner")
    config_path = codex_layer / "config.toml"
    if not config_path.exists():
        return
    _assert_regular_unlinked_file(config_path, "workspace_codex_config")
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    forbidden = {"hooks", "mcp_servers", "sqlite_home"}.intersection(config)
    if forbidden:
        raise SafeRunnerError(
            "workspace_codex_config_contains_runtime_surfaces:"
            + ",".join(sorted(forbidden))
        )


def _validate_layout(
    *,
    codex_home: Path,
    sqlite_home: Path,
    protected_real_codex_home: Path,
    workspace: Path,
) -> tuple[Path, Path, Path, Path]:
    real = _canonical(protected_real_codex_home, must_exist=True)
    work = _canonical(workspace, must_exist=True)
    isolated = _canonical(codex_home, must_exist=False)
    sqlite = _canonical(sqlite_home, must_exist=False)
    default_real = _canonical(Path.home() / ".codex", must_exist=False)
    if isolated == real or isolated == default_real:
        raise SafeRunnerError("isolated_codex_home_is_real_codex_home")
    if _paths_overlap(isolated, real) or _paths_overlap(isolated, default_real):
        raise SafeRunnerError("isolated_codex_home_overlaps_real_codex_home")
    if _paths_overlap(sqlite, real) or _paths_overlap(sqlite, default_real):
        raise SafeRunnerError("sqlite_home_overlaps_real_codex_home")
    if _paths_overlap(sqlite, isolated):
        raise SafeRunnerError("sqlite_home_must_be_independent_from_codex_home")
    if _is_within(isolated, work) or _is_within(sqlite, work):
        raise SafeRunnerError("credential_or_sqlite_profile_must_not_live_in_workspace")
    _assert_plain_root(real, "protected_real_codex_home")
    _assert_plain_root(isolated, "isolated_codex_home")
    _assert_plain_root(sqlite, "sqlite_home")
    return isolated, sqlite, real, work


def _render_profile_config(spec: ProfileSpec) -> str:
    if not _PROVIDER_NAME.fullmatch(spec.provider_name):
        raise SafeRunnerError("provider_name_invalid")
    if spec.preferred_auth_method not in {"apikey", "chatgpt"}:
        raise SafeRunnerError("preferred_auth_method_invalid")
    if not spec.model.strip() or not spec.provider_base_url.strip():
        raise SafeRunnerError("model_and_provider_url_required")
    provider_url = urlsplit(spec.provider_base_url)
    if (
        provider_url.scheme not in {"http", "https"}
        or not provider_url.hostname
        or provider_url.username is not None
        or provider_url.password is not None
        or provider_url.query
        or provider_url.fragment
    ):
        raise SafeRunnerError("provider_base_url_must_not_embed_credentials_or_query")
    provider = spec.provider_name
    return "\n".join(
        (
            f"model = {_toml_string(spec.model)}",
            f"model_provider = {_toml_string(provider)}",
            f"preferred_auth_method = {_toml_string(spec.preferred_auth_method)}",
            'cli_auth_credentials_store = "file"',
            "",
            "[features]",
            "hooks = true",
            "",
            f"[model_providers.{provider}]",
            f"name = {_toml_string(provider)}",
            f"base_url = {_toml_string(spec.provider_base_url)}",
            'wire_api = "responses"',
            "requires_openai_auth = true",
            "",
        )
    )


def _quote_command(arguments: Sequence[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(list(arguments))
    return shlex.join(arguments)


def _render_hooks(spec: ProfileSpec) -> str:
    command = _quote_command(
        (
            str(spec.hook_python),
            "-m",
            "shared_context.hook_adapter",
            "--agent",
            "codex",
            "--event",
            "UserPromptSubmit",
            "--home",
            str(spec.runtime_home),
        )
    )
    payload = {
        "hooks": {
            "UserPromptSubmit": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                            "timeout": 2,
                            "additionalContextLimit": 1600,
                        }
                    ]
                }
            ]
        },
        "description": "shared-context isolated consumer black-box hook",
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def prepare_profile(spec: ProfileSpec) -> dict[str, Any]:
    isolated, sqlite, real, workspace = _validate_layout(
        codex_home=spec.codex_home,
        sqlite_home=spec.sqlite_home,
        protected_real_codex_home=spec.protected_real_codex_home,
        workspace=spec.workspace,
    )
    runtime = _canonical(spec.runtime_home, must_exist=True)
    hook_python = _canonical(spec.hook_python, must_exist=True)
    default_shared_context_home = _canonical(
        Path.home() / ".shared-context",
        must_exist=False,
    )
    default_codex_home = _canonical(Path.home() / ".codex", must_exist=False)
    if (
        _paths_overlap(runtime, real)
        or _paths_overlap(runtime, default_codex_home)
        or _paths_overlap(runtime, default_shared_context_home)
    ):
        raise SafeRunnerError("runtime_home_overlaps_real_user_state")
    if not (runtime / "team-broker").is_dir():
        raise SafeRunnerError("isolated_runtime_team_home_missing")
    if _is_within(hook_python, real):
        raise SafeRunnerError("hook_python_must_not_live_in_real_codex_home")
    _assert_regular_unlinked_file(hook_python, "hook_python")
    for target, label in ((isolated, "isolated_codex_home"), (sqlite, "sqlite_home")):
        if target.exists() and any(target.iterdir()):
            raise SafeRunnerError(f"{label}_must_be_new_or_empty:{target}")
        target.mkdir(parents=True, exist_ok=True)
    config_text = _render_profile_config(spec)
    hooks_text = _render_hooks(
        ProfileSpec(
            codex_home=isolated,
            sqlite_home=sqlite,
            protected_real_codex_home=real,
            workspace=workspace,
            runtime_home=runtime,
            hook_python=hook_python,
            model=spec.model,
            provider_name=spec.provider_name,
            provider_base_url=spec.provider_base_url,
            preferred_auth_method=spec.preferred_auth_method,
        )
    )
    config_path = isolated / "config.toml"
    hooks_path = isolated / "hooks.json"
    _write_text_atomic(config_path, config_text)
    _write_text_atomic(hooks_path, hooks_text)
    manifest = {
        "schema": PROFILE_SCHEMA,
        "created_at_unix_ns": time.time_ns(),
        "provenance": "generated_from_explicit_non_secret_arguments",
        "session_strategy": "app_server_ephemeral_only",
        "codex_home": str(isolated),
        "sqlite_home": str(sqlite),
        "protected_real_codex_home": str(real),
        "workspace": str(workspace),
        "runtime_home": str(runtime),
        "hook_python": str(hook_python),
        "config_sha256": _sha256_text(config_text),
        "hooks_sha256": _sha256_text(hooks_text),
        "credential_storage": "isolated_file_only",
        "credential_created_or_read": False,
        "config_copied": False,
        "auth_copied": False,
        "links_allowed": False,
    }
    _write_text_atomic(
        isolated / PROFILE_MANIFEST,
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )
    _assert_tree_has_no_links(isolated, "isolated_codex_home")
    _assert_tree_has_no_links(sqlite, "sqlite_home")
    return manifest


def _load_profile(spec: RunSpec) -> dict[str, Any]:
    isolated, sqlite, real, workspace = _validate_layout(
        codex_home=spec.codex_home,
        sqlite_home=spec.sqlite_home,
        protected_real_codex_home=spec.protected_real_codex_home,
        workspace=spec.workspace,
    )
    if not isolated.is_dir() or not sqlite.is_dir():
        raise SafeRunnerError("isolated_profile_directories_missing")
    _assert_workspace_layer_is_closed(workspace)
    _assert_tree_has_no_links(isolated, "isolated_codex_home")
    _assert_tree_has_no_links(sqlite, "sqlite_home")
    for forbidden_root in ("plugins", "packages", "marketplaces"):
        if (isolated / forbidden_root).exists():
            raise SafeRunnerError(
                f"isolated_profile_contains_unapproved_runtime_surface:{forbidden_root}"
            )
    manifest_path = isolated / PROFILE_MANIFEST
    config_path = isolated / "config.toml"
    hooks_path = isolated / "hooks.json"
    for path, label in (
        (manifest_path, "profile_manifest"),
        (config_path, "isolated_config"),
        (hooks_path, "isolated_hooks"),
    ):
        _assert_regular_unlinked_file(path, label)
    auth_path = isolated / "auth.json"
    if auth_path.exists():
        _assert_regular_unlinked_file(auth_path, "isolated_auth")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") != PROFILE_SCHEMA:
        raise SafeRunnerError("profile_schema_invalid")
    expected_paths = {
        "codex_home": isolated,
        "sqlite_home": sqlite,
        "protected_real_codex_home": real,
        "workspace": workspace,
    }
    for key, expected in expected_paths.items():
        if _canonical(Path(str(manifest.get(key, ""))), must_exist=True) != expected:
            raise SafeRunnerError(f"profile_{key}_mismatch")
    if manifest.get("session_strategy") != "app_server_ephemeral_only":
        raise SafeRunnerError("profile_session_strategy_invalid")
    if manifest.get("provenance") != "generated_from_explicit_non_secret_arguments":
        raise SafeRunnerError("profile_provenance_invalid")
    if manifest.get("config_copied") is not False or manifest.get("auth_copied") is not False:
        raise SafeRunnerError("profile_copy_provenance_invalid")
    for key in ("runtime_home", "hook_python"):
        _canonical(Path(str(manifest.get(key, ""))), must_exist=True)
    if _sha256_file(config_path) != manifest.get("config_sha256"):
        raise SafeRunnerError("isolated_config_changed_or_copied")
    if _sha256_file(hooks_path) != manifest.get("hooks_sha256"):
        raise SafeRunnerError("isolated_hooks_changed")
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    allowed_top_level = {
        "model",
        "model_provider",
        "preferred_auth_method",
        "cli_auth_credentials_store",
        "features",
        "model_providers",
    }
    if set(config).difference(allowed_top_level):
        raise SafeRunnerError("isolated_config_contains_unapproved_fields")
    if config.get("cli_auth_credentials_store") != "file":
        raise SafeRunnerError("isolated_credentials_must_use_file_store")
    if "mcp_servers" in config or "sqlite_home" in config:
        raise SafeRunnerError("mcp_and_sqlite_must_be_process_local")
    return manifest


def _metadata_snapshot(root: Path) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []

    def visit(path: Path, relative: str) -> None:
        try:
            metadata = path.stat(follow_symlinks=False)
        except OSError as exc:
            raise SafeRunnerError(f"host_metadata_read_failed:{path}:{exc}") from exc
        mode = metadata.st_mode
        kind = (
            "symlink"
            if _is_reparse(path)
            else "directory"
            if stat.S_ISDIR(mode)
            else "file"
            if stat.S_ISREG(mode)
            else "other"
        )
        entries.append(
            {
                "path": relative,
                "kind": kind,
                "size": int(metadata.st_size),
                "mtime_ns": int(metadata.st_mtime_ns),
                "ctime_ns": int(metadata.st_ctime_ns),
                "device": int(metadata.st_dev),
                "inode": int(metadata.st_ino),
                "links": int(metadata.st_nlink),
            }
        )
        if kind != "directory":
            return
        try:
            children = sorted(path.iterdir(), key=lambda item: item.name.casefold())
        except OSError as exc:
            raise SafeRunnerError(f"host_directory_enumeration_failed:{path}:{exc}") from exc
        for child in children:
            child_relative = child.name if relative == "." else f"{relative}/{child.name}"
            visit(child, child_relative)

    visit(root, ".")
    encoded = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return {
        "entry_count": len(entries),
        "metadata_sha256": _sha256_bytes(encoded),
        "entries": entries,
        "file_contents_read": False,
        "credential_contents_read": False,
    }


def _metadata_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict[str, Any]]:
    left = {entry["path"]: entry for entry in before["entries"]}
    right = {entry["path"]: entry for entry in after["entries"]}
    changes: list[dict[str, Any]] = []
    for path in sorted(set(left) | set(right), key=str.casefold):
        if left.get(path) == right.get(path):
            continue
        change_kind = "modified"
        if path not in left:
            change_kind = "created"
        elif path not in right:
            change_kind = "deleted"
        changes.append(
            {
                "path_sha256": _sha256_text(path),
                "change_kind": change_kind,
            }
        )
    return changes


def _file_metadata(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    metadata = path.stat(follow_symlinks=False)
    return {
        "size": int(metadata.st_size),
        "mtime_ns": int(metadata.st_mtime_ns),
        "ctime_ns": int(metadata.st_ctime_ns),
        "device": int(metadata.st_dev),
        "inode": int(metadata.st_ino),
        "links": int(metadata.st_nlink),
        "contents_read": False,
    }


def _build_mcp_override(manifest: Mapping[str, Any], enabled_tools: Sequence[str]) -> str:
    tools = tuple(dict.fromkeys(enabled_tools))
    if not tools:
        raise SafeRunnerError("shared_context_mcp_requires_enabled_tools")
    unknown = [name for name in tools if name not in SAFE_CONSUMER_TOOLS]
    if unknown:
        raise SafeRunnerError(f"unsafe_or_unknown_mcp_tools:{','.join(unknown)}")
    if any(not _TOOL_NAME.fullmatch(name) for name in tools):
        raise SafeRunnerError("mcp_tool_name_invalid")
    python = Path(str(manifest["hook_python"]))
    workspace = Path(str(manifest["workspace"]))
    runtime_home = Path(str(manifest["runtime_home"]))
    team_home = runtime_home / "team-broker"
    env_file = workspace / "shared-context" / ".env"
    team_env_file = workspace / "shared-context" / "shared-context.team.env"
    args = ["-m", "shared_context.mcp.server"]
    args_toml = ",".join(_toml_string(item) for item in args)
    tools_toml = ",".join(_toml_string(item) for item in tools)
    approvals = ",".join(f'{item}={{approval_mode="approve"}}' for item in tools)
    environment = ",".join(
        (
            f'SHARED_CONTEXT_HOME={_toml_string(str(runtime_home))}',
            f'SHARED_CONTEXT_TEAM_HOME={_toml_string(str(team_home))}',
            f'SHARED_CONTEXT_ENV_FILE={_toml_string(str(env_file))}',
            f'SHARED_CONTEXT_TEAM_ENV_FILE={_toml_string(str(team_env_file))}',
        )
    )
    return (
        "mcp_servers={shared-context={"
        f"command={_toml_string(str(python))},"
        f"args=[{args_toml}],"
        "required=true,startup_timeout_sec=120,"
        f"enabled_tools=[{tools_toml}],"
        f"env={{{environment}}},"
        f"tools={{{approvals}}}"
        "}}"
    )


def build_app_server_command(spec: RunSpec, manifest: Mapping[str, Any]) -> list[str]:
    if not spec.codex_command:
        raise SafeRunnerError("codex_command_required")
    sqlite = _canonical(spec.sqlite_home, must_exist=True)
    if spec.mcp_mode == "disabled":
        if spec.enabled_tools:
            raise SafeRunnerError("enabled_tools_require_shared_context_mcp")
        mcp_override = "mcp_servers={}"
    elif spec.mcp_mode == "shared-context":
        mcp_override = _build_mcp_override(manifest, spec.enabled_tools)
    else:
        raise SafeRunnerError("mcp_mode_invalid")
    command = [
        *spec.codex_command,
        "-c",
        f"sqlite_home={_toml_string(str(sqlite))}",
        "-c",
        mcp_override,
        "--dangerously-bypass-hook-trust",
        "app-server",
        "--listen",
        "stdio://",
    ]
    tail = command[len(spec.codex_command) :]
    forbidden = {"resume", "--last", "--ephemeral", "exec"}
    if forbidden.intersection(tail):
        raise SafeRunnerError("persistent_or_resume_command_forbidden")
    return command


def _child_environment(codex_home: Path, sqlite_home: Path) -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if name.upper() in _SAFE_ENV_NAMES
    }
    environment["CODEX_HOME"] = str(codex_home)
    environment["CODEX_SQLITE_HOME"] = str(sqlite_home)
    environment["PYTHONUTF8"] = "1"
    for name in (
        "CODEX_ACCESS_TOKEN",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CHATGPT_ACCESS_TOKEN",
        "CODEX_THREAD_ID",
        "CODEX_PERMISSION_PROFILE",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
    ):
        environment.pop(name, None)
    return environment


def _reader(stream: Any, destination: queue.Queue[str | None], capture: list[str]) -> None:
    try:
        for line in iter(stream.readline, ""):
            capture.append(line)
            destination.put(line)
    finally:
        destination.put(None)


class AppServerClient:
    def __init__(self, process: subprocess.Popen[str], timeout_seconds: float) -> None:
        self.process = process
        self.deadline = time.monotonic() + timeout_seconds
        self.messages: list[dict[str, Any]] = []
        self.invalid_lines = 0
        self.sent_methods: list[str] = []
        self._next_id = 1
        self.stdout_queue: queue.Queue[str | None] = queue.Queue()
        self.stdout_capture: list[str] = []
        self.stderr_capture: list[str] = []
        self.stdout_thread = threading.Thread(
            target=_reader,
            args=(process.stdout, self.stdout_queue, self.stdout_capture),
            daemon=True,
        )
        stderr_queue: queue.Queue[str | None] = queue.Queue()
        self.stderr_thread = threading.Thread(
            target=_reader,
            args=(process.stderr, stderr_queue, self.stderr_capture),
            daemon=True,
        )
        self.stdout_thread.start()
        self.stderr_thread.start()

    def _send(self, message: Mapping[str, Any]) -> None:
        if self.process.stdin is None or self.process.stdin.closed:
            raise SafeRunnerError("app_server_stdin_unavailable")
        method = message.get("method")
        if isinstance(method, str):
            self.sent_methods.append(method)
        self.process.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")))
        self.process.stdin.write("\n")
        self.process.stdin.flush()

    def _receive(self) -> dict[str, Any]:
        while time.monotonic() < self.deadline:
            remaining = max(0.01, self.deadline - time.monotonic())
            try:
                line = self.stdout_queue.get(timeout=min(0.25, remaining))
            except queue.Empty:
                continue
            if line is None:
                raise SafeRunnerError("app_server_stdout_closed")
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                self.invalid_lines += 1
                continue
            if not isinstance(message, dict):
                self.invalid_lines += 1
                continue
            self.messages.append(message)
            return message
        raise SafeRunnerError("app_server_protocol_timeout")

    def request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        self._send({"method": method, "id": request_id, "params": dict(params)})
        while True:
            message = self._receive()
            if message.get("id") != request_id or "method" in message:
                continue
            if "error" in message:
                error = message.get("error")
                code = error.get("code") if isinstance(error, dict) else "unknown"
                raise SafeRunnerError(f"app_server_response_error:{method}:{code}")
            result = message.get("result")
            if not isinstance(result, dict):
                raise SafeRunnerError(f"app_server_result_invalid:{method}")
            return result

    def wait_notification(
        self,
        method: str,
        predicate: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        def matches(message: Mapping[str, Any]) -> bool:
            return message.get("method") == method and (predicate is None or predicate(message))

        for message in self.messages:
            if matches(message):
                return message
        while True:
            message = self._receive()
            if matches(message):
                return message

    def initialize(self) -> None:
        self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "shared-context-consumer-blackbox",
                    "title": "Shared Context Consumer Black-box",
                    "version": "1.0.0",
                },
                "capabilities": {"experimentalApi": True},
            },
        )
        self._send({"method": "initialized", "params": {}})

    def read_account(self) -> dict[str, Any]:
        result = self.request("account/read", {"refreshToken": False})
        account = result.get("account")
        return {
            "authenticated": isinstance(account, dict) or result.get("requiresOpenaiAuth") is False,
            "account_type": account.get("type") if isinstance(account, dict) else None,
            "plan_type": account.get("planType") if isinstance(account, dict) else None,
            "requires_openai_auth": result.get("requiresOpenaiAuth"),
            "refresh_requested": False,
            "credential_fields_recorded": False,
        }

    def start_ephemeral_thread(self, workspace: Path) -> str:
        result = self.request(
            "thread/start",
            {
                "cwd": str(workspace),
                "approvalPolicy": "never",
                "sandbox": "read-only",
                "ephemeral": True,
                "serviceName": "shared_context_consumer_blackbox",
            },
        )
        thread = result.get("thread")
        if not isinstance(thread, dict) or not isinstance(thread.get("id"), str):
            raise SafeRunnerError("thread_start_result_invalid")
        if thread.get("ephemeral") is not True:
            raise SafeRunnerError("thread_start_not_ephemeral")
        thread_id = str(thread["id"])
        self.wait_notification(
            "thread/started",
            lambda message: (
                str(message.get("params", {}).get("thread", {}).get("id", ""))
                == thread_id
                and message.get("params", {}).get("thread", {}).get("ephemeral") is True
            ),
        )
        return thread_id

    def run_turn(self, thread_id: str, workspace: Path, prompt: str) -> dict[str, Any]:
        result = self.request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": [{"type": "text", "text": prompt}],
                "cwd": str(workspace),
                "approvalPolicy": "never",
                "sandboxPolicy": {
                    "type": "readOnly",
                    "access": {"type": "fullAccess"},
                },
            },
        )
        turn = result.get("turn")
        if not isinstance(turn, dict) or not isinstance(turn.get("id"), str):
            raise SafeRunnerError("turn_start_result_invalid")
        turn_id = str(turn["id"])
        completed = self.wait_notification(
            "turn/completed",
            lambda message: str(message.get("params", {}).get("turn", {}).get("id", ""))
            == turn_id,
        )
        final_turn = completed.get("params", {}).get("turn", {})
        status_value = str(final_turn.get("status", ""))
        if status_value != "completed":
            raise SafeRunnerError(f"turn_not_completed:{status_value or 'unknown'}")
        answer = ""
        for message in self.messages:
            if message.get("method") != "item/completed":
                continue
            item = message.get("params", {}).get("item", {})
            if item.get("type") == "agentMessage" and item.get("phase") in {None, "final_answer"}:
                answer = str(item.get("text", answer))
        return {
            "id_sha256": _sha256_text(turn_id),
            "status": status_value,
            "answer": answer,
        }

    def close(self) -> int:
        if self.process.stdin is not None and not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.stdout_thread.join(timeout=2)
        self.stderr_thread.join(timeout=2)
        return int(self.process.returncode)


def _validate_prompts(spec: RunSpec) -> list[tuple[Path, str, str]]:
    if len(spec.prompts) > MAX_TURNS:
        raise SafeRunnerError("too_many_turns")
    if not spec.prompts:
        if spec.allow_model_turns or spec.turn_confirmation:
            raise SafeRunnerError("turn_authorization_without_prompts")
        return []
    if not spec.allow_model_turns or spec.turn_confirmation != TURN_CONFIRMATION:
        raise SafeRunnerError("explicit_model_turn_authorization_required")
    workspace = _canonical(spec.workspace, must_exist=True)
    protected_roots = (
        _canonical(spec.protected_real_codex_home, must_exist=True),
        _canonical(Path.home() / ".codex", must_exist=False),
        _canonical(spec.codex_home, must_exist=True),
        _canonical(spec.sqlite_home, must_exist=True),
    )
    resolved: list[tuple[Path, str, str]] = []
    for prompt_path in spec.prompts:
        raw_path = prompt_path.expanduser().absolute()
        if _is_reparse(raw_path):
            raise SafeRunnerError(f"prompt_file_must_not_be_linked:{raw_path}")
        path = _canonical(prompt_path, must_exist=True)
        if not _is_within(path, workspace):
            raise SafeRunnerError(f"prompt_file_must_live_in_workspace:{path}")
        if any(_is_within(path, root) for root in protected_roots):
            raise SafeRunnerError(f"prompt_file_overlaps_protected_state:{path}")
        if _is_reparse(path) or path.stat(follow_symlinks=False).st_nlink != 1:
            raise SafeRunnerError(f"prompt_file_must_not_be_linked:{path}")
        value = path.read_text(encoding="utf-8")
        encoded = value.encode("utf-8")
        if not encoded or len(encoded) > MAX_PROMPT_BYTES:
            raise SafeRunnerError(f"prompt_size_invalid:{path}")
        resolved.append((path, value, _sha256_bytes(encoded)))
    return resolved


def _scan_file_for_value(path: Path, value: bytes) -> bool:
    overlap = max(0, len(value) - 1)
    carry = b""
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            candidate = carry + block
            if value in candidate:
                return True
            carry = candidate[-overlap:] if overlap else b""
    return False


def _thread_persistence_witness(codex_home: Path, sqlite_home: Path, thread_id: str) -> dict[str, Any]:
    candidates: set[Path] = set()
    path_match = False
    for root in (codex_home / "sessions", codex_home / "archived_sessions"):
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if thread_id in path.as_posix():
                path_match = True
            if path.is_file() and not _is_reparse(path):
                candidates.add(path)
    for path in (codex_home / "history.jsonl", codex_home / "session_index.jsonl"):
        if path.is_file() and not _is_reparse(path):
            candidates.add(path)
    for path in codex_home.glob("state_*.sqlite*"):
        if path.is_file() and not _is_reparse(path):
            candidates.add(path)
    for path in sqlite_home.rglob("*"):
        if path.is_file() and not _is_reparse(path):
            candidates.add(path)
    needle = thread_id.encode("utf-8")
    byte_match = False
    errors: list[str] = []
    for path in sorted(candidates, key=lambda item: str(item).casefold()):
        try:
            byte_match = byte_match or _scan_file_for_value(path, needle)
        except OSError as exc:
            errors.append(f"{path}:{exc}")
    absent = not path_match and not byte_match and not errors
    return {
        "thread_id_sha256": _sha256_text(thread_id),
        "raw_thread_id_recorded": False,
        "paths_scanned": len(candidates),
        "path_match": path_match,
        "state_bytes_match": byte_match,
        "scan_error_count": len(errors),
        "absent_from_isolated_persistent_state": absent,
        "credential_file_scanned": False,
        "protected_real_home_scanned_for_contents": False,
    }


def _redact_message(value: Any, aliases: Mapping[str, str], key: str = "") -> Any:
    if isinstance(value, str):
        if value in aliases:
            return aliases[value]
        if any(part in key.casefold() for part in _REDACTED_KEY_PARTS):
            return "<redacted>"
        return value
    if isinstance(value, list):
        return [_redact_message(item, aliases, key) for item in value]
    if isinstance(value, dict):
        return {
            str(item_key): _redact_message(item, aliases, str(item_key))
            for item_key, item in value.items()
            if str(item_key).casefold() not in {"email", "accesstoken", "refreshtoken"}
        }
    return value


def _profile_integrity(manifest: Mapping[str, Any], codex_home: Path) -> dict[str, Any]:
    config = codex_home / "config.toml"
    hooks = codex_home / "hooks.json"
    return {
        "config_unchanged": _sha256_file(config) == manifest.get("config_sha256"),
        "hooks_unchanged": _sha256_file(hooks) == manifest.get("hooks_sha256"),
        "credential_contents_read_by_runner": False,
    }


def run_blackbox(
    spec: RunSpec,
    *,
    process_factory: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
) -> dict[str, Any]:
    prompts = _validate_prompts(spec)
    manifest = _load_profile(spec)
    isolated = _canonical(spec.codex_home, must_exist=True)
    sqlite = _canonical(spec.sqlite_home, must_exist=True)
    real = _canonical(spec.protected_real_codex_home, must_exist=True)
    workspace = _canonical(spec.workspace, must_exist=True)
    output = _canonical(spec.output_dir, must_exist=False)
    if output.exists():
        raise SafeRunnerError(f"output_directory_already_exists:{output}")
    default_codex_home = _canonical(Path.home() / ".codex", must_exist=False)
    if (
        _is_within(output, real)
        or _is_within(output, default_codex_home)
        or _is_within(output, isolated)
        or _is_within(output, sqlite)
    ):
        raise SafeRunnerError("output_directory_overlaps_protected_or_runtime_state")
    output.mkdir(parents=True)
    started_at = time.time_ns()
    host_before = _metadata_snapshot(real)
    auth_before = _file_metadata(isolated / "auth.json")
    command = build_app_server_command(spec, manifest)
    executable = _canonical(Path(spec.codex_command[0]), must_exist=True)
    _assert_regular_unlinked_file(executable, "codex_executable")
    if (
        not executable.is_file()
        or _is_reparse(executable)
        or any(
            _is_within(executable, root)
            for root in (real, default_codex_home, isolated, sqlite)
        )
    ):
        raise SafeRunnerError("codex_executable_must_be_plain_and_outside_protected_state")
    executable_sha256 = _sha256_file(executable)
    command_digest = _sha256_text(json.dumps(command, ensure_ascii=False, separators=(",", ":")))
    environment = _child_environment(isolated, sqlite)
    process: subprocess.Popen[str] | None = None
    client: AppServerClient | None = None
    protocol_error: str | None = None
    account: dict[str, Any] | None = None
    thread_id: str | None = None
    turn_results: list[dict[str, Any]] = []
    exit_code: int | None = None
    try:
        process = process_factory(
            command,
            cwd=workspace,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        client = AppServerClient(process, spec.timeout_seconds)
        client.initialize()
        account = client.read_account()
        if prompts and not account["authenticated"]:
            raise SafeRunnerError("isolated_profile_not_authenticated")
        thread_id = client.start_ephemeral_thread(workspace)
        for _path, prompt, _digest in prompts:
            turn_results.append(client.run_turn(thread_id, workspace, prompt))
    except (OSError, SafeRunnerError, subprocess.SubprocessError) as exc:
        protocol_error = f"{type(exc).__name__}:{exc}"
    finally:
        if client is not None:
            try:
                exit_code = client.close()
            except (OSError, SafeRunnerError, subprocess.SubprocessError) as exc:
                protocol_error = protocol_error or f"{type(exc).__name__}:{exc}"
        elif process is not None:
            process.kill()
            process.wait(timeout=5)
            exit_code = process.returncode
    host_after = _metadata_snapshot(real)
    host_changes = _metadata_changes(host_before, host_after)
    host_unchanged = host_before["metadata_sha256"] == host_after["metadata_sha256"]
    profile_integrity = _profile_integrity(manifest, isolated)
    auth_after = _file_metadata(isolated / "auth.json")
    no_turn_auth_unchanged = not prompts and auth_before == auth_after
    persistence = (
        _thread_persistence_witness(isolated, sqlite, thread_id)
        if thread_id is not None
        else None
    )
    messages = client.messages if client is not None else []
    aliases: dict[str, str] = {}
    if thread_id is not None:
        aliases[thread_id] = "thread_1"
    for index, result in enumerate(turn_results, start=1):
        for message in messages:
            turn = message.get("params", {}).get("turn", {})
            raw_id = turn.get("id") if isinstance(turn, dict) else None
            if isinstance(raw_id, str) and _sha256_text(raw_id) == result["id_sha256"]:
                aliases[raw_id] = f"turn_{index}"
    transcript = [_redact_message(message, aliases) for message in messages]
    _write_text_atomic(
        output / "protocol-events.json",
        json.dumps(transcript, ensure_ascii=False, indent=2) + "\n",
    )
    stderr = "".join(client.stderr_capture) if client is not None else ""
    accepted = (
        protocol_error is None
        and exit_code == 0
        and client is not None
        and client.invalid_lines == 0
        and client.sent_methods.count("turn/start") == len(prompts)
        and thread_id is not None
        and len(turn_results) == len(prompts)
        and all(item["status"] == "completed" for item in turn_results)
        and host_unchanged
        and profile_integrity["config_unchanged"]
        and profile_integrity["hooks_unchanged"]
        and (bool(prompts) or no_turn_auth_unchanged)
        and persistence is not None
        and persistence["absent_from_isolated_persistent_state"] is True
    )
    evidence = {
        "schema": RUN_SCHEMA,
        "started_at_unix_ns": started_at,
        "finished_at_unix_ns": time.time_ns(),
        "accepted": accepted,
        "mode": "no_turn" if not prompts else "single_turn" if len(prompts) == 1 else "multi_turn",
        "command": {
            "sha256": command_digest,
            "executable_sha256": executable_sha256,
            "raw_command_recorded": False,
            "contains_exec": False,
            "contains_resume": False,
            "contains_last": False,
            "contains_persistent_session": False,
            "model_argument_supplied": False,
            "reasoning_argument_supplied": False,
        },
        "protocol": {
            "initialize_sent": client is not None and "initialize" in client.sent_methods,
            "account_read_sent": client is not None and "account/read" in client.sent_methods,
            "account": account,
            "thread_start_sent": client is not None and "thread/start" in client.sent_methods,
            "ephemeral_requested": True,
            "ephemeral_observed": thread_id is not None,
            "turn_request_count": client.sent_methods.count("turn/start") if client is not None else 0,
            "turn_completed_count": len(turn_results),
            "same_process_same_thread": True,
            "invalid_stdout_line_count": client.invalid_lines if client is not None else None,
            "error": protocol_error,
        },
        "thread": {
            "id_sha256": _sha256_text(thread_id) if thread_id is not None else None,
            "raw_id_recorded": False,
            "persistence": persistence,
        },
        "turns": [
            {
                **result,
                "prompt_path": str(prompts[index][0]),
                "prompt_sha256": prompts[index][2],
            }
            for index, result in enumerate(turn_results)
        ],
        "mcp": {
            "mode": spec.mcp_mode,
            "configured_only_by_process_override": True,
            "enabled_tools": list(spec.enabled_tools),
        },
        "host_protection": {
            "before_metadata_sha256": host_before["metadata_sha256"],
            "after_metadata_sha256": host_after["metadata_sha256"],
            "entry_count_before": host_before["entry_count"],
            "entry_count_after": host_after["entry_count"],
            "unchanged": host_unchanged,
            "changes": host_changes,
            "file_contents_read": False,
            "credential_contents_read": False,
        },
        "isolated_profile": {
            "codex_home": str(isolated),
            "sqlite_home": str(sqlite),
            "manifest_schema": manifest["schema"],
            "config_and_hooks_generated_not_copied": True,
            "links_allowed": False,
            "auth_metadata_before": auth_before,
            "auth_metadata_after": auth_after,
            "no_turn_auth_unchanged": no_turn_auth_unchanged if not prompts else None,
            **profile_integrity,
        },
        "process": {
            "exit_code": exit_code,
            "stderr_sha256": _sha256_text(stderr),
            "stderr_bytes": len(stderr.encode("utf-8")),
            "raw_stderr_recorded": False,
            "credential_environment_forwarded": False,
        },
    }
    _write_text_atomic(
        output / "run.json",
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
    )
    return evidence


def _profile_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("prepare", help="Create a new isolated, credential-free Codex profile.")
    parser.add_argument("--codex-home", type=Path, required=True)
    parser.add_argument("--sqlite-home", type=Path, required=True)
    parser.add_argument("--protected-real-codex-home", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--runtime-home", type=Path, required=True)
    parser.add_argument("--hook-python", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--provider-name", required=True)
    parser.add_argument("--provider-base-url", required=True)
    parser.add_argument("--preferred-auth-method", choices=("apikey", "chatgpt"), default="apikey")


def _run_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("run", help="Run no-turn, single-turn, or in-process multi-turn App Server evidence.")
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--codex-home", type=Path, required=True)
    parser.add_argument("--sqlite-home", type=Path, required=True)
    parser.add_argument("--protected-real-codex-home", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--prompt-file", type=Path, action="append", default=[])
    parser.add_argument("--allow-model-turns", action="store_true")
    parser.add_argument("--turn-confirmation", default="")
    parser.add_argument("--mcp-mode", choices=("disabled", "shared-context"), default="disabled")
    parser.add_argument("--enabled-tool", action="append", default=[])
    parser.add_argument("--timeout-seconds", type=float, default=300.0)


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Safety-first Codex consumer black-box runner.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    _profile_parser(subparsers)
    _run_parser(subparsers)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    try:
        if args.command == "prepare":
            evidence = prepare_profile(
                ProfileSpec(
                    codex_home=args.codex_home,
                    sqlite_home=args.sqlite_home,
                    protected_real_codex_home=args.protected_real_codex_home,
                    workspace=args.workspace,
                    runtime_home=args.runtime_home,
                    hook_python=args.hook_python,
                    model=args.model,
                    provider_name=args.provider_name,
                    provider_base_url=args.provider_base_url,
                    preferred_auth_method=args.preferred_auth_method,
                )
            )
            print(json.dumps({"schema": evidence["schema"], "prepared": True}, separators=(",", ":")))
            return 0
        evidence = run_blackbox(
            RunSpec(
                codex_command=(str(_canonical(args.codex, must_exist=True)),),
                codex_home=args.codex_home,
                sqlite_home=args.sqlite_home,
                protected_real_codex_home=args.protected_real_codex_home,
                workspace=args.workspace,
                output_dir=args.output_dir,
                prompts=tuple(args.prompt_file),
                allow_model_turns=bool(args.allow_model_turns),
                turn_confirmation=args.turn_confirmation,
                mcp_mode=args.mcp_mode,
                enabled_tools=tuple(args.enabled_tool),
                timeout_seconds=args.timeout_seconds,
            )
        )
        print(
            json.dumps(
                {
                    "schema": evidence["schema"],
                    "accepted": evidence["accepted"],
                    "mode": evidence["mode"],
                    "real_codex_home_unchanged": evidence["host_protection"]["unchanged"],
                },
                separators=(",", ":"),
            )
        )
        return 0 if evidence["accepted"] else 3
    except (OSError, SafeRunnerError, ValueError, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        print(f"consumer_blackbox_failed:{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
