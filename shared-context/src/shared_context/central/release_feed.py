from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..contracts.http_server import BinaryFileResponse

RELEASE_FEED_SCHEMA = "shared_context_release_feed.v1"
RELEASES_LATEST_PATH = "/releases/latest"
RELEASES_DOWNLOAD_PREFIX = "/releases/download/"

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class CentralReleaseFeed:
    """Serves signed-by-hash Workbench and Client hot-update artifacts from <team_root>/releases/."""

    def __init__(self, team_root: Path) -> None:
        self.releases_dir = Path(team_root).expanduser().resolve() / "releases"

    def _read_manifest(self) -> dict[str, Any] | None:
        manifest_path = self.releases_dir / "latest.json"
        if not manifest_path.is_file():
            return None
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict) or raw.get("schema") != RELEASE_FEED_SCHEMA:
            return None
        build_number = raw.get("build_number")
        if isinstance(build_number, bool) or not isinstance(build_number, int) or build_number < 1:
            return None
        artifacts = raw.get("artifacts")
        if not isinstance(artifacts, dict):
            return None

        valid_artifacts: dict[str, dict[str, Any]] = {}
        root_resolved = self.releases_dir.resolve()
        for kind in ("workbench", "client"):
            entry = artifacts.get(kind)
            if not isinstance(entry, dict):
                continue
            filename = str(entry.get("filename") or "").strip()
            sha256 = str(entry.get("sha256") or "").strip().lower()
            if not _SAFE_FILENAME_RE.fullmatch(filename) or not _SHA256_RE.fullmatch(sha256):
                continue
            candidate = (root_resolved / filename).resolve()
            if candidate.parent != root_resolved or not candidate.is_file():
                continue
            size_bytes = candidate.stat().st_size
            if size_bytes <= 0:
                continue
            valid_artifacts[kind] = {
                "filename": filename,
                "sha256": sha256,
                "size_bytes": size_bytes,
                "release_id": str(entry.get("release_id") or ""),
                "download_path": f"{RELEASES_DOWNLOAD_PREFIX}{filename}",
            }

        if not valid_artifacts:
            return None
        return {
            "schema": RELEASE_FEED_SCHEMA,
            "version": str(raw.get("version") or ""),
            "build_number": build_number,
            "published_at": str(raw.get("published_at") or ""),
            "notes": str(raw.get("notes") or ""),
            "platform": str(raw.get("platform") or "win-x64"),
            "artifacts": valid_artifacts,
        }

    def latest(self) -> dict[str, Any]:
        manifest = self._read_manifest()
        if manifest is None:
            return {"status": "no_release", "available": False, "release": None}
        return {"status": "ok", "available": True, "release": manifest}

    def resolve_download(self, filename: str) -> BinaryFileResponse:
        clean = str(filename or "").strip()
        if not _SAFE_FILENAME_RE.fullmatch(clean):
            raise ValueError("release_artifact_filename_invalid")
        manifest = self._read_manifest()
        if manifest is None:
            raise ValueError("release_artifact_not_found")
        allowed = {
            entry["filename"]
            for entry in manifest["artifacts"].values()
            if isinstance(entry, dict) and entry.get("filename")
        }
        if clean not in allowed:
            raise ValueError("release_artifact_not_found")
        root_resolved = self.releases_dir.resolve()
        candidate = (root_resolved / clean).resolve()
        if candidate.parent != root_resolved or not candidate.is_file():
            raise ValueError("release_artifact_not_found")
        return BinaryFileResponse(path=candidate, size=candidate.stat().st_size)
