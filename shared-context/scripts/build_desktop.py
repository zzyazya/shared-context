from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def _build_env() -> dict[str, str]:
    env = os.environ.copy()
    extra_dirs: list[str] = []
    if os.name == "nt":
        profile = env.get("USERPROFILE", "")
        appdata = env.get("APPDATA", "")
        for candidate in (
            r"C:\Program Files\nodejs",
            os.path.join(appdata, "npm") if appdata else "",
            os.path.join(profile, ".cargo", "bin") if profile else "",
        ):
            if candidate and Path(candidate).is_dir():
                extra_dirs.append(candidate)
    if extra_dirs:
        env["PATH"] = os.pathsep.join([*extra_dirs, env.get("PATH", "")])
    return env


def build(output: Path, *, skip_compile: bool = False) -> Path:
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src"))
    from shared_context.version import __version__

    desktop_dir = root / "desktop"
    exe_path = desktop_dir / "src-tauri" / "target" / "release" / "shared-context-workbench.exe"

    if not skip_compile:
        env = _build_env()
        pnpm_bin = shutil.which("pnpm", path=env["PATH"]) or shutil.which("pnpm.cmd", path=env["PATH"])
        if not pnpm_bin:
            raise RuntimeError("pnpm_not_found_in_path")
        if not (desktop_dir / "node_modules").is_dir():
            subprocess.run([pnpm_bin, "install", "--frozen-lockfile"], cwd=desktop_dir, env=env, check=True)
        subprocess.run([pnpm_bin, "tauri", "build", "--no-bundle"], cwd=desktop_dir, env=env, check=True)

    if not exe_path.is_file():
        raise FileNotFoundError(f"workbench_executable_missing: {exe_path}")

    target = output.resolve() / "shared-context-workbench"
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(exe_path, target / "shared-context-workbench.exe")

    files = {
        path.relative_to(target).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(target.rglob("*"))
        if path.is_file()
    }
    manifest = {
        "schema": "shared_context_workbench_release.v1",
        "version": __version__,
        "build_number": time.time_ns(),
        "built_at_epoch": int(time.time()),
        "platform": "win-x64",
        "executable": "shared-context-workbench.exe",
        "files": files,
    }
    manifest["release_id"] = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    (target / "workbench-release.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Build portable Shared Context Desktop Workbench (Tauri v2)")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1] / "dist")
    parser.add_argument("--skip-compile", action="store_true", help="Package existing release exe without recompiling")
    args = parser.parse_args()
    out_dir = build(args.output, skip_compile=args.skip_compile)
    print(json.dumps({"status": "ok", "output": str(out_dir)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
