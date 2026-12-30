"""Deterministic 1080p studio video & keyframe renderer using Chrome + Playwright + FFmpeg.

Each episode HTML exposes:
  - window.SCENE_META = { width, height, fps, duration, keyframes: [{name, t}, ...] }
  - window.renderAt(t: number) -> void

Usage:
  # Fast keyframe-only preview (2-3s) for visual inspection:
  python render_scene.py <scene.html> --preview-only

  # Full 1080p H.264 MP4 + cover.png + keyframes:
  python render_scene.py <scene.html>
"""

from __future__ import annotations

import argparse
import base64
import json
from pathlib import Path
import subprocess
import sys
import time

import imageio_ffmpeg
from playwright.sync_api import sync_playwright

CHROME_CANDIDATES = (
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)


def find_browser_exe() -> str:
    for p in CHROME_CANDIDATES:
        if p.is_file():
            return str(p)
    raise FileNotFoundError("No local Chrome or Edge executable found.")


def render_scene(
    scene_html: Path,
    *,
    output_dir: Path | None = None,
    preview_only: bool = False,
    fps_override: int | None = None,
    crf: int = 17,
) -> dict[str, object]:
    scene_path = scene_html.resolve()
    out_dir = (output_dir or scene_path.parent).resolve()
    frames_dir = out_dir / "keyframes"
    frames_dir.mkdir(parents=True, exist_ok=True)

    browser_exe = find_browser_exe()
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    url = scene_path.as_uri()

    started = time.perf_counter()
    saved_keyframes: list[str] = []
    mp4_path = out_dir / "demo.mp4"
    cover_path = out_dir / "cover.png"

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=browser_exe,
            headless=True,
            args=[
                "--disable-gpu-sandbox",
                "--font-render-hinting=none",
                "--force-color-profile=srgb",
                "--hide-scrollbars",
                "--no-sandbox",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1920, "height": 1080},
            device_scale_factor=1,
        )
        page = context.new_page()
        page.goto(url, wait_until="load")
        page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")

        meta = page.evaluate("() => window.SCENE_META")
        width = int(meta.get("width", 1920))
        height = int(meta.get("height", 1080))
        fps = int(fps_override or meta.get("fps", 30))
        duration = float(meta.get("duration", 40.0))
        keyframes = list(meta.get("keyframes") or [])

        if width != 1920 or height != 1080:
            page.set_viewport_size({"width": width, "height": height})

        cdp = context.new_cdp_session(page)

        def capture_bytes(fmt: str = "png", quality: int | None = None) -> bytes:
            params: dict[str, object] = {"format": fmt}
            if quality is not None and fmt == "jpeg":
                params["quality"] = quality
            res = cdp.send("Page.captureScreenshot", params)
            return base64.b64decode(res["data"])

        # 1. Capture lossless PNG keyframes + cover.png
        for kf in keyframes:
            name = str(kf["name"])
            t = float(kf["t"])
            page.evaluate("(t) => window.renderAt(t)", t)
            png_bytes = capture_bytes("png")
            if name == "cover":
                cover_path.write_bytes(png_bytes)
                saved_keyframes.append(str(cover_path))
            else:
                target = frames_dir / f"{name}.png"
                target.write_bytes(png_bytes)
                saved_keyframes.append(str(target))

        total_frames = 0
        if not preview_only:
            total_frames = max(1, int(round(duration * fps)))
            ffmpeg_cmd = [
                ffmpeg_exe,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-framerate",
                str(fps),
                "-i",
                "-",
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                str(crf),
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(mp4_path),
            ]
            proc = subprocess.Popen(
                ffmpeg_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin is not None
            try:
                for frame_idx in range(total_frames):
                    t = frame_idx / fps
                    page.evaluate("(t) => window.renderAt(t)", t)
                    jpg_bytes = capture_bytes("jpeg", quality=96)
                    proc.stdin.write(jpg_bytes)
                    if (frame_idx + 1) % 150 == 0 or frame_idx + 1 == total_frames:
                        pct = (frame_idx + 1) * 100.0 / total_frames
                        print(
                            f"RENDER_PROGRESS {frame_idx + 1}/{total_frames} ({pct:.1f}%)",
                            flush=True,
                        )
            finally:
                proc.stdin.close()
                stderr_text = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
                ret = proc.wait()
                if ret != 0:
                    raise RuntimeError(f"ffmpeg failed (exit={ret}): {stderr_text}")

        browser.close()

    elapsed = round(time.perf_counter() - started, 2)
    return {
        "status": "ok",
        "scene": str(scene_path),
        "preview_only": preview_only,
        "width": width,
        "height": height,
        "fps": fps,
        "duration_s": duration,
        "total_frames": total_frames,
        "elapsed_s": elapsed,
        "mp4": str(mp4_path) if not preview_only else None,
        "mp4_size_mb": round(mp4_path.stat().st_size / (1024 * 1024), 2) if (not preview_only and mp4_path.is_file()) else None,
        "keyframes": saved_keyframes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Render deterministic 1080p demo scene to MP4 + keyframes")
    parser.add_argument("scene_html", type=Path)
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--preview-only", action="store_true")
    parser.add_argument("--fps", type=int, default=None)
    parser.add_argument("--crf", type=int, default=17)
    args = parser.parse_args()
    result = render_scene(
        args.scene_html,
        output_dir=args.output_dir,
        preview_only=args.preview_only,
        fps_override=args.fps,
        crf=args.crf,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
