"""Silent self-updater for standalone frozen ``shared-context-client.exe`` (Sidecar).

Covers the scenario where Desktop Workbench is closed (not running in tray),
while the background Sidecar keeps serving AI/MCP requests.  Shares the exact
same ``hot-update.lock``, ``auto-update-state.json``, ``desktop-workbench.json``
(``auto_update`` pref, default ``True``), and ``shared-context-active.json``
contract with the Tauri Workbench updater so both never race or loop.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Iterator
from urllib import request as urlrequest
import zipfile

from ..contracts.http_client import (
    configure_dns_fallback_cache,
    urlopen as service_urlopen,
)
from ..contracts.storage import atomic_write_bytes
from ..contracts.utils import now_iso

CLIENT_AUTO_UPDATE_STARTUP_DELAY_SECONDS = 20
CLIENT_AUTO_UPDATE_INTERVAL_SECONDS = 180
CLIENT_AUTO_UPDATE_COOLDOWN_SECONDS = 600
CLIENT_AUTO_UPDATE_MAX_CONSECUTIVE_ATTEMPTS = 2
HOT_UPDATE_LOCK_STALE_SECONDS = 600


def resolve_mcp_manager_root() -> Path:
    configured = str(os.environ.get("QZ_MCP_HOME") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        return (Path(local_app) / "QZ" / "Mcp").resolve()
    return (Path.home() / ".local" / "share" / "QZ" / "Mcp").resolve()


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(
        path,
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )


def read_auto_update_enabled(mcp_root: Path) -> bool:
    prefs = _read_json(mcp_root / "desktop-workbench.json")
    val = prefs.get("auto_update")
    return True if val is None else bool(val)


@contextmanager
def _hot_update_file_lock(mcp_root: Path, *, owner: str = "sidecar") -> Iterator[bool]:
    mcp_root.mkdir(parents=True, exist_ok=True)
    lock_path = mcp_root / "hot-update.lock"
    if lock_path.exists():
        try:
            age = time.time() - lock_path.stat().st_mtime
            if age >= HOT_UPDATE_LOCK_STALE_SECONDS:
                lock_path.unlink(missing_ok=True)
        except OSError:
            pass
    fd: int | None = None
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(
            fd,
            json.dumps({"owner": owner, "pid": os.getpid(), "epoch": int(time.time())}).encode("utf-8") + b"\n",
        )
        os.close(fd)
        fd = None
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        yield False
        return
    try:
        yield True
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _resolve_central_connection(home: Path) -> tuple[str, str] | None:
    cfg = _read_json(home / "config.json")
    central = cfg.get("central") if isinstance(cfg.get("central"), dict) else {}
    url = str(central.get("url") or "").strip().rstrip("/")
    token = str(central.get("token") or "").strip()
    if not url:
        return None
    return url, token


def _http_get_json(url: str, token: str, timeout: float = 6.0) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urlrequest.Request(url, headers=headers, method="GET")
    with service_urlopen(req, timeout=timeout) as resp:
        raw = resp.read(2 * 1024 * 1024)
    parsed = json.loads(raw.decode("utf-8-sig"))
    return parsed if isinstance(parsed, dict) else {}


def _download_and_verify_sha256(url: str, token: str, dest: Path, expected_sha256: str, timeout: float = 180.0) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urlrequest.Request(url, headers=headers, method="GET")
    hasher = hashlib.sha256()
    with service_urlopen(req, timeout=timeout) as resp, dest.open("wb") as out:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            hasher.update(chunk)
    actual = hasher.hexdigest()
    if actual.casefold() != expected_sha256.casefold():
        dest.unlink(missing_ok=True)
        raise ValueError(f"sha256_mismatch: expected={expected_sha256} actual={actual}")


def _extract_zip_safely(zip_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            rel = info.filename.replace("\\", "/")
            if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                raise ValueError(f"zip_path_traversal:{rel}")
            target = (resolved_root / rel).resolve()
            if not target.is_relative_to(resolved_root):
                raise ValueError(f"zip_path_traversal:{rel}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=256 * 1024)


def _local_client_identity(mcp_root: Path, running_exe: Path | None = None) -> tuple[str, int]:
    active = _read_json(mcp_root / "shared-context-active.json")
    active_exe_raw = str(active.get("executable") or "").strip()
    candidate_dir = Path(active_exe_raw).parent if active_exe_raw else (running_exe.parent if running_exe else None)
    manifest = _read_json(candidate_dir / "client-release.json") if candidate_dir else {}
    rel_id = str(manifest.get("release_id") or active.get("release_id") or "").strip()
    build_num = int(active.get("feed_build_number") or 0)
    if build_num <= 0:
        raw_bn = int(manifest.get("build_number") or active.get("build_number") or 0)
        if 0 < raw_bn < 1_000_000:
            build_num = raw_bn
    return rel_id, build_num


def _prune_old_client_releases(mcp_root: Path, keep_dir: Path, keep_fallback: int = 1) -> None:
    releases_dir = mcp_root / "client-releases"
    if not releases_dir.is_dir():
        return
    keep_name = keep_dir.name.casefold()
    others = [
        p for p in releases_dir.iterdir()
        if p.is_dir() and p.name.casefold() != keep_name
    ]
    others.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for stale in others[keep_fallback:]:
        shutil.rmtree(stale, ignore_errors=True)


def _default_spawn_restart(new_exe: Path, home: Path, team_home: Path) -> None:
    cmd = [
        str(new_exe),
        "cli",
        "--home",
        str(home),
        "--team-home",
        str(team_home),
        "service",
        "restart",
        "--mode",
        "sidecar",
    ]
    env = dict(os.environ)
    env["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"] = "0"
    env["SHARED_CONTEXT_ENV_FILE"] = str(home / "member.env")
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "cwd": str(new_exe.parent),
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)


def _append_log(home: Path, payload: dict[str, Any]) -> None:
    try:
        log_path = home / "logs" / "services" / "auto-update.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_iso(), **payload}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def check_and_apply_client_auto_update(
    *,
    home: Path,
    team_home: Path,
    mcp_root: Path | None = None,
    force_allow_non_frozen: bool = False,
    restart_spawner: Callable[[Path, Path, Path], None] | None = None,
) -> dict[str, Any]:
    """Check Central Broker release feed and silently self-update frozen Sidecar if newer."""
    if not force_allow_non_frozen:
        if sys.platform != "win32" or not getattr(sys, "frozen", False):
            return {"status": "skipped", "reason": "not_frozen_windows_client"}

    root = mcp_root.expanduser().resolve() if mcp_root is not None else resolve_mcp_manager_root()
    if not read_auto_update_enabled(root):
        return {"status": "skipped", "reason": "auto_update_disabled"}

    conn = _resolve_central_connection(home)
    if conn is None:
        return {"status": "skipped", "reason": "central_not_configured"}
    configure_dns_fallback_cache(home / "dns-fallback-cache.json")
    central_url, token = conn

    try:
        body = _http_get_json(f"{central_url}/releases/latest", token, timeout=6.0)
    except Exception as exc:
        return {"status": "unreachable", "reason": f"{type(exc).__name__}: {exc}"}

    if body.get("available") is not True or not isinstance(body.get("release"), dict):
        return {"status": "no_release"}

    release = body["release"]
    artifacts = release.get("artifacts") if isinstance(release.get("artifacts"), dict) else {}
    cli_art = artifacts.get("client") if isinstance(artifacts.get("client"), dict) else None
    if not cli_art:
        return {"status": "up_to_date", "reason": "no_client_artifact"}

    remote_build = int(release.get("build_number") or 0)
    remote_rel_id = str(cli_art.get("release_id") or "").strip()
    remote_sha = str(cli_art.get("sha256") or "").strip().lower()
    dl_path = str(cli_art.get("download_path") or "").strip()
    if not remote_sha or not dl_path:
        return {"status": "skipped", "reason": "incomplete_client_artifact"}

    running_exe = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None
    local_rel_id, local_build = _local_client_identity(root, running_exe)
    needs_update = (
        bool(remote_rel_id and remote_rel_id != local_rel_id)
        or (not remote_rel_id and remote_build > local_build)
    )

    state_path = root / "auto-update-state.json"
    attempt_key = f"client:b{remote_build}:{remote_sha[:12]}"
    if not needs_update:
        state = _read_json(state_path)
        if state.get("client_last_attempt_key") or int(state.get("client_consecutive_attempts") or 0) > 0:
            state["client_last_attempt_key"] = ""
            state["client_consecutive_attempts"] = 0
            state["client_last_synced_build"] = remote_build
            _write_json_atomic(state_path, state)
        return {"status": "up_to_date", "build_number": remote_build}

    # Circuit breaker against restart loops
    now_secs = int(time.time())
    state = _read_json(state_path)
    if str(state.get("client_last_attempt_key") or "") == attempt_key:
        attempts = int(state.get("client_consecutive_attempts") or 0)
        last_epoch = int(state.get("client_last_attempt_epoch") or 0)
        if attempts >= CLIENT_AUTO_UPDATE_MAX_CONSECUTIVE_ATTEMPTS:
            return {"status": "skipped_loop_guard", "build_number": remote_build}
        if now_secs - last_epoch < CLIENT_AUTO_UPDATE_COOLDOWN_SECONDS:
            return {"status": "skipped_cooldown", "build_number": remote_build}

    with _hot_update_file_lock(root, owner="sidecar") as acquired:
        if not acquired:
            return {"status": "already_updating", "reason": "hot_update_lock_busy"}

        # Record attempt before switching
        prev_attempts = (
            int(state.get("client_consecutive_attempts") or 0)
            if str(state.get("client_last_attempt_key") or "") == attempt_key
            else 0
        )
        state.update(
            {
                "client_last_attempt_key": attempt_key,
                "client_consecutive_attempts": prev_attempts + 1,
                "client_last_attempt_epoch": now_secs,
            }
        )
        _write_json_atomic(state_path, state)

        stamp = int(time.time() * 1000)
        staging_zip = root / "staging" / f"client-b{remote_build}-{stamp}.zip"
        extract_tmp = root / "staging" / f"client-extract-{stamp}"
        target_dir = root / "client-releases" / f"b{remote_build}-{remote_sha[:8]}"
        try:
            _download_and_verify_sha256(f"{central_url}{dl_path}", token, staging_zip, remote_sha)
            _extract_zip_safely(staging_zip, extract_tmp)
            staging_zip.unlink(missing_ok=True)
            extracted_exe = extract_tmp / "shared-context-client.exe"
            if not extracted_exe.is_file():
                raise ValueError("client_archive_missing_executable")
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            if target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=True)
            extract_tmp.rename(target_dir)
        except Exception as exc:
            staging_zip.unlink(missing_ok=True)
            shutil.rmtree(extract_tmp, ignore_errors=True)
            state["client_last_error"] = f"{type(exc).__name__}: {exc}"
            _write_json_atomic(state_path, state)
            _append_log(home, {"event": "client_auto_update_failed", "build": remote_build, "error": str(exc)})
            return {"status": "error", "reason": str(exc)}

        final_exe = target_dir / "shared-context-client.exe"
        extracted_manifest = _read_json(target_dir / "client-release.json")
        final_rel_id = str(extracted_manifest.get("release_id") or remote_rel_id).strip()
        final_build_num = int(extracted_manifest.get("build_number") or remote_build)

        active_path = root / "shared-context-active.json"
        active_obj = _read_json(active_path)
        active_obj["executable"] = str(final_exe)
        if final_rel_id:
            active_obj["release_id"] = final_rel_id
        active_obj["build_number"] = final_build_num
        active_obj["feed_build_number"] = remote_build
        _write_json_atomic(active_path, active_obj)

        _prune_old_client_releases(root, target_dir, keep_fallback=1)
        _append_log(
            home,
            {
                "event": "client_auto_update_restarting",
                "build": remote_build,
                "executable": str(final_exe),
            },
        )
        spawner = restart_spawner or _default_spawn_restart
        spawner(final_exe, home, team_home)
        return {
            "status": "restarting",
            "build_number": remote_build,
            "executable": str(final_exe),
        }


__all__ = [
    "CLIENT_AUTO_UPDATE_INTERVAL_SECONDS",
    "CLIENT_AUTO_UPDATE_STARTUP_DELAY_SECONDS",
    "check_and_apply_client_auto_update",
    "read_auto_update_enabled",
    "resolve_mcp_manager_root",
]
