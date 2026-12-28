"""Plane-isolated central storage administration (v4).

Guarantees that resetting or reindexing any business data plane
(``playbooks``, ``designs``, ``artifacts``, ``handoffs``, ``conflicts``,
``feedback``) NEVER touches the protected ``identity`` plane (devices,
members, projects, scopes).
"""

from __future__ import annotations

from pathlib import Path
import shutil
from typing import Any, Callable

from ..contracts.paths import ContextPaths
from ..contracts.utils import now_iso


RESETTABLE_PLANES = frozenset(
    {"playbooks", "designs", "artifacts", "handoffs", "conflicts", "feedback"}
)
REINDEXABLE_PLANES = frozenset({"playbooks", "designs"})


class CentralPlaneManager:
    """Inspect, reindex, and independently reset central storage planes."""

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        playbooks_getter: Callable[[], Any],
        designs_getter: Callable[[], Any] | None = None,
        artifacts_resetter: Callable[[], dict[str, Any]] | None = None,
        handoffs_resetter: Callable[[], dict[str, Any]] | None = None,
        conflicts_resetter: Callable[[], dict[str, Any]] | None = None,
        feedback_resetter: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self._playbooks_getter = playbooks_getter
        self._designs_getter = designs_getter
        self._artifacts_resetter = artifacts_resetter
        self._handoffs_resetter = handoffs_resetter
        self._conflicts_resetter = conflicts_resetter
        self._feedback_resetter = feedback_resetter

    def _dir_stats(self, path: Path) -> dict[str, Any]:
        if not path.exists():
            return {"root": str(path), "exists": False, "file_count": 0, "total_bytes": 0}
        files = [p for p in path.rglob("*") if p.is_file()]
        return {
            "root": str(path),
            "exists": True,
            "file_count": len(files),
            "total_bytes": sum(p.stat().st_size for p in files),
        }

    def _identity_stats(self) -> dict[str, Any]:
        team_root = self.paths.team_root
        protected = [
            team_root / "authenticated-endpoints.json",
            team_root / "users",
            team_root / "projects",
            team_root / "scopes",
            team_root / "identity",
        ]
        present = [str(p) for p in protected if p.exists()]
        return {
            "plane": "identity",
            "storage_kind": "protected_json",
            "protected": True,
            "resettable": False,
            "paths": present,
        }

    def status(self) -> dict[str, Any]:
        team_root = self.paths.team_root
        planes: dict[str, Any] = {
            "identity": self._identity_stats(),
            "playbooks": {
                "plane": "playbooks",
                "storage_kind": "markdown_vault",
                "protected": False,
                "resettable": True,
                "reindexable": True,
                **self._playbooks_getter().stats(),
            },
        }
        if self._designs_getter is not None:
            designs = self._designs_getter()
            designs_stats = (
                designs.stats()
                if hasattr(designs, "stats")
                else self._dir_stats(team_root / "designs")
            )
            planes["designs"] = {
                "plane": "designs",
                "storage_kind": "markdown_vault",
                "protected": False,
                "resettable": True,
                "reindexable": True,
                **designs_stats,
            }
        planes["artifacts"] = {
            "plane": "artifacts",
            "storage_kind": "derived_sqlite",
            "protected": False,
            "resettable": True,
            "reindexable": False,
            **self._dir_stats(team_root / "artifact-registry"),
        }
        planes["handoffs"] = {
            "plane": "handoffs",
            "storage_kind": "sqlite_and_media",
            "protected": False,
            "resettable": True,
            "reindexable": False,
            **self._dir_stats(team_root / "work-intents"),
        }
        planes["conflicts"] = {
            "plane": "conflicts",
            "storage_kind": "ephemeral_sqlite",
            "protected": False,
            "resettable": True,
            "reindexable": False,
            **self._dir_stats(team_root / "conflicts"),
        }
        planes["feedback"] = {
            "plane": "feedback",
            "storage_kind": "sqlite",
            "protected": False,
            "resettable": True,
            "reindexable": False,
            **self._dir_stats(team_root / "feedback"),
        }
        return {
            "status": "ok",
            "team_root": str(team_root),
            "checked_at": now_iso(),
            "planes": planes,
        }

    def reindex(self, plane: str = "all") -> dict[str, Any]:
        target = str(plane or "all").strip().casefold()
        if target == "all":
            targets = sorted(REINDEXABLE_PLANES)
        elif target in REINDEXABLE_PLANES:
            targets = [target]
        else:
            raise ValueError(f"plane_not_reindexable:{target}")
        results: dict[str, Any] = {}
        if "playbooks" in targets:
            results["playbooks"] = self._playbooks_getter().reindex()
        if "designs" in targets and self._designs_getter is not None:
            designs = self._designs_getter()
            if hasattr(designs, "reindex"):
                results["designs"] = designs.reindex()
        return {
            "status": "ok",
            "reindexed": results,
            "completed_at": now_iso(),
        }

    def reset(
        self,
        plane: str,
        *,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        target = str(plane or "").strip().casefold()
        if target == "identity":
            raise PermissionError("identity_plane_is_protected")
        if target not in RESETTABLE_PLANES:
            raise ValueError(f"plane_not_resettable:{target}")

        if target == "playbooks":
            outcome = self._playbooks_getter().reset(project_id=project_id or None)
        elif target == "designs":
            if self._designs_getter is None or not hasattr(self._designs_getter(), "reset"):
                raise ValueError("designs_vault_unavailable")
            outcome = self._designs_getter().reset(project_id=project_id or None)
        elif target == "artifacts":
            if self._artifacts_resetter is not None:
                outcome = self._artifacts_resetter()
            else:
                outcome = self._wipe_dir(self.paths.team_root / "artifact-registry", target)
        elif target == "handoffs":
            if self._handoffs_resetter is not None:
                outcome = self._handoffs_resetter()
            else:
                outcome = self._wipe_dir(self.paths.team_root / "work-intents", target)
        elif target == "conflicts":
            if self._conflicts_resetter is not None:
                outcome = self._conflicts_resetter()
            else:
                outcome = self._wipe_dir(self.paths.team_root / "conflicts", target)
        elif target == "feedback":
            if self._feedback_resetter is not None:
                outcome = self._feedback_resetter()
            else:
                outcome = self._wipe_dir(self.paths.team_root / "feedback", target)
        else:
            raise ValueError(f"plane_not_resettable:{target}")

        return {
            "status": "ok",
            "plane": target,
            "identity_preserved": True,
            "result": outcome,
            "completed_at": now_iso(),
        }

    def _wipe_dir(self, path: Path, plane: str) -> dict[str, Any]:
        resolved = path.resolve()
        team_root = self.paths.team_root.resolve()
        if not resolved.is_relative_to(team_root) or resolved == team_root:
            raise ValueError("unsafe_plane_reset_path")
        removed = 0
        if resolved.is_dir():
            removed = sum(1 for p in resolved.rglob("*") if p.is_file())
            shutil.rmtree(resolved, ignore_errors=True)
        resolved.mkdir(parents=True, exist_ok=True)
        return {"plane": plane, "removed_files": removed}


__all__ = [
    "CentralPlaneManager",
    "REINDEXABLE_PLANES",
    "RESETTABLE_PLANES",
]
