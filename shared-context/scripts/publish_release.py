"""One-command hot-update release publisher for Shared Context Central Broker.

Builds (or reuses staged) Workbench and/or Client artifacts, increments the
monotonic build_number, writes <team_home>/releases/latest.json with SHA-256
checksums, prunes older release artifacts on the host, and optionally refreshes
the Unity bootstrap distribution zip.

Examples:
    python scripts/publish_release.py --notes "接入公司 CodeMaker Hub 免 Key 代理"
    python scripts/publish_release.py --component workbench --notes "调整工作台界面"
    python scripts/publish_release.py --component client --notes "优化 Sidecar 同步"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from shared_context.central.release_feed import RELEASE_FEED_SCHEMA  # noqa: E402
from shared_context.version import __version__  # noqa: E402


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _discover_broker_host() -> tuple[Path | None, Path | None]:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        return None, None
    reg = _read_json(Path(local) / "QZ" / "Mcp" / "broker-host.json")
    home = Path(str(reg["home"])) if reg.get("home") else None
    team_home = Path(str(reg["team_home"])) if reg.get("team_home") else None
    return home, team_home


def _zip_directory(source_dir: Path, destination_zip: Path) -> None:
    destination_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination_zip.with_suffix(".zip.tmp")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(source_dir.rglob("*")):
                if item.is_file():
                    zf.write(item, item.relative_to(source_dir).as_posix())
        os.replace(tmp, destination_zip)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _prune_central_releases(releases_dir: Path, keep_filenames: set[str], keep_extra_files: int = 2) -> list[str]:
    removed: list[str] = []
    candidates = [
        p
        for p in releases_dir.iterdir()
        if p.is_file() and p.name != "latest.json" and p.name not in keep_filenames
    ]
    candidates.sort(key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for stale in candidates[keep_extra_files:]:
        try:
            stale.unlink()
            removed.append(stale.name)
        except OSError:
            pass
    return removed


def publish_release(
    *,
    team_home: Path,
    broker_state_home: Path | None,
    config_path: Path,
    component: str = "all",
    notes: str = "",
    skip_compile: bool = False,
    workbench_dir: Path | None = None,
    client_dir: Path | None = None,
) -> dict[str, Any]:
    releases_dir = team_home.resolve() / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)
    previous = _read_json(releases_dir / "latest.json")
    prev_build = int(previous.get("build_number") or 0)
    build_number = prev_build + 1
    prev_artifacts = previous.get("artifacts") if isinstance(previous.get("artifacts"), dict) else {}

    artifacts: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="sc-release-publish-") as td:
        stage_dir = Path(td)
        build_wb = component in {"all", "workbench"}
        build_client = component in {"all", "client"}

        if build_wb:
            if workbench_dir is not None:
                wb_out = workbench_dir.resolve()
            else:
                cmd = [sys.executable, str(ROOT / "scripts" / "build_desktop.py"), "--output", str(stage_dir)]
                if skip_compile:
                    cmd.append("--skip-compile")
                subprocess.run(cmd, cwd=ROOT, check=True)
                wb_out = stage_dir / "shared-context-workbench"
            wb_exe = wb_out / "shared-context-workbench.exe"
            wb_manifest = _read_json(wb_out / "workbench-release.json")
            if not wb_exe.is_file():
                raise FileNotFoundError(f"workbench_exe_missing: {wb_exe}")
            wb_filename = f"shared-context-workbench-b{build_number}.exe"
            wb_dest = releases_dir / wb_filename
            shutil.copy2(wb_exe, wb_dest)
            artifacts["workbench"] = {
                "filename": wb_filename,
                "sha256": _sha256_file(wb_dest),
                "size_bytes": wb_dest.stat().st_size,
                "release_id": str(wb_manifest.get("release_id") or ""),
            }
        elif isinstance(prev_artifacts.get("workbench"), dict):
            prev_wb = prev_artifacts["workbench"]
            if (releases_dir / str(prev_wb.get("filename") or "")).is_file():
                artifacts["workbench"] = dict(prev_wb)

        if build_client:
            if client_dir is not None:
                cli_out = client_dir.resolve()
            else:
                cmd = [
                    sys.executable,
                    str(ROOT / "scripts" / "build_member.py"),
                    "--output",
                    str(stage_dir),
                    "--config",
                    str(config_path.resolve()),
                ]
                if broker_state_home is not None:
                    cmd.extend(["--broker-state-home", str(broker_state_home.resolve())])
                subprocess.run(cmd, cwd=ROOT, check=True)
                cli_out = stage_dir / "shared-context-client"
            cli_exe = cli_out / "shared-context-client.exe"
            cli_manifest = _read_json(cli_out / "client-release.json")
            if not cli_exe.is_file():
                raise FileNotFoundError(f"client_exe_missing: {cli_exe}")
            cli_filename = f"shared-context-client-b{build_number}-win-x64.zip"
            cli_dest = releases_dir / cli_filename
            _zip_directory(cli_out, cli_dest)
            artifacts["client"] = {
                "filename": cli_filename,
                "sha256": _sha256_file(cli_dest),
                "size_bytes": cli_dest.stat().st_size,
                "release_id": str(cli_manifest.get("release_id") or ""),
            }
        elif isinstance(prev_artifacts.get("client"), dict):
            prev_cli = prev_artifacts["client"]
            if (releases_dir / str(prev_cli.get("filename") or "")).is_file():
                artifacts["client"] = dict(prev_cli)

    feed = {
        "schema": RELEASE_FEED_SCHEMA,
        "version": __version__,
        "build_number": build_number,
        "published_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "notes": notes.strip(),
        "platform": "win-x64",
        "artifacts": artifacts,
    }
    _atomic_write_json(releases_dir / "latest.json", feed)
    keep = {entry["filename"] for entry in artifacts.values() if entry.get("filename")}
    pruned = _prune_central_releases(releases_dir, keep_filenames=keep, keep_extra_files=2)
    return {
        "status": "ok",
        "feed_path": str(releases_dir / "latest.json"),
        "build_number": build_number,
        "version": __version__,
        "artifacts": artifacts,
        "pruned_old_artifacts": pruned,
    }


def main() -> int:
    default_home, default_team_home = _discover_broker_host()
    parser = argparse.ArgumentParser(description="Publish Shared Context hot-update release to Central Broker")
    parser.add_argument("--component", choices=["all", "workbench", "client"], default="all")
    parser.add_argument("--notes", default="", help="Release notes shown in colleagues' Workbench update banner")
    parser.add_argument("--team-home", type=Path, default=default_team_home)
    parser.add_argument("--broker-state-home", type=Path, default=default_home)
    parser.add_argument("--config", type=Path, default=ROOT / "shared-context.config.json")
    parser.add_argument("--skip-compile", action="store_true", help="Reuse existing Tauri release exe")
    parser.add_argument("--workbench-dir", type=Path, default=None, help="Use an already-staged workbench directory")
    parser.add_argument("--client-dir", type=Path, default=None, help="Use an already-staged client directory")
    args = parser.parse_args()
    if args.team_home is None:
        raise SystemExit("ERROR: --team-home is required (or register broker-host.json first)")
    result = publish_release(
        team_home=args.team_home,
        broker_state_home=args.broker_state_home,
        config_path=args.config,
        component=args.component,
        notes=args.notes,
        skip_compile=args.skip_compile,
        workbench_dir=args.workbench_dir,
        client_dir=args.client_dir,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
