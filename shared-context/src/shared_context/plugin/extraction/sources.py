from __future__ import annotations

from bisect import bisect_right
from pathlib import Path
import stat
from typing import Any, Callable

from ...contracts.models import Identity, LocalPolicies, WorkspaceRecord
from ...contracts.utils import now_iso, stable_id
from ..source_reader import (
    discover_context_inventory,
    display_path,
    resource_type_for_path,
)
from ..state import LocalState
from .models import SourceRef


ROUTE1_SOURCE_CURSOR_SCHEMA = "route1_source_cursor.v1"


class WorkspaceSourceCollector:
    """Collects Route 1 project-context asset candidates for the enabled workspace."""

    def __init__(self, state: LocalState, policies: LocalPolicies):
        self.state = state
        self.policies = policies
        self.cursor_path = state.paths.runtime / "route1_source_cursors.json"
        self._pending: dict[str, Any] | None = None
        self.coverage: dict[str, Any] = {}
        self.inventory_source_displays: set[str] = set()

    def collect(
        self,
        workspace: WorkspaceRecord,
        identity: Identity,
        limit: int = 300,
        cancel_check: Callable[[], None] | None = None,
    ) -> list[SourceRef]:
        check = cancel_check or (lambda: None)
        check()
        root = Path(workspace.root_path).resolve()
        batch_limit = max(1, min(1000, int(limit)))
        inventory = discover_context_inventory(
            root,
            self.policies,
            limit=0,
            cancel_check=check,
        )
        check()
        inventory_complete = inventory.complete
        inventory_errors = list(inventory.error_codes)
        readme_error_count = 0
        try:
            readme = find_root_readme(root)
        except OSError as exc:
            readme = None
            inventory_complete = False
            readme_error_count = 1
            inventory_errors.append(
                f"root_readme_stat:{type(exc).__name__}"
            )
        candidates = list(inventory.paths)
        resolved_candidates: set[Path] = set()
        for path in candidates:
            check()
            resolved_candidates.add(path.resolve())
        check()
        if readme is not None and readme.resolve() not in resolved_candidates:
            candidates.append(readme)
        keyed_candidates: list[tuple[tuple[str, str], Path, str]] = []
        for path in candidates:
            check()
            display = display_path(path, root)
            keyed_candidates.append(
                (source_order_key(display), path, display)
            )
        check()
        keyed_candidates.sort(key=lambda item: item[0])
        check()
        candidates = [item[1] for item in keyed_candidates]
        displays: list[str] = []
        for item in keyed_candidates:
            check()
            displays.append(item[2])
        self.inventory_source_displays = set(displays)
        check()
        inventory_digest = stable_id(
            "route1_inventory",
            "\n".join(displays),
        )
        check()
        root_id = stable_id("workspace_root", str(root))
        runtime, entry = self._read_cursor(workspace.workspace_id, root_id)
        expected_generation = int(entry.get("generation", 0) or 0)
        previous_cursor = str(entry.get("last_source_display", ""))
        order_keys: list[tuple[str, str]] = []
        for item in displays:
            check()
            order_keys.append(source_order_key(item))
        start = bisect_right(order_keys, source_order_key(previous_cursor))
        wrapped = bool(candidates and previous_cursor and start >= len(candidates))
        if wrapped:
            start = 0
        selected = candidates[start : start + batch_limit]
        selected_displays = displays[start : start + batch_limit]
        next_cursor = selected_displays[-1] if selected_displays else ""
        has_more = bool(start + len(selected) < len(candidates))
        self._pending = {
            "runtime": runtime,
            "workspace_id": workspace.workspace_id,
            "root_id": root_id,
            "expected_generation": expected_generation,
            "expected_cursor": previous_cursor,
            "next_cursor": next_cursor,
            "candidate_count": len(candidates),
            "inventory_digest": inventory_digest,
            "selected_count": len(selected),
            "has_more": has_more,
            "wrapped": wrapped,
            "inventory_complete": inventory_complete,
            "inventory_error_codes": sorted(set(inventory_errors)),
            "cycle": int(entry.get("cycle", 0) or 0) + (1 if wrapped else 0),
        }
        refs: list[SourceRef] = []
        for path in selected:
            check()
            refs.append(
                self._source_ref(
                path,
                root,
                identity,
                is_readme_hint=bool(readme and path.resolve() == readme.resolve()),
            )
            )
        self.coverage = {
            "schema_version": ROUTE1_SOURCE_CURSOR_SCHEMA,
            "candidate_count": len(candidates),
            "inventory_digest": inventory_digest,
            "batch_limit": batch_limit,
            "batch_count": len(selected),
            "has_more_in_cycle": has_more,
            "wrapped_to_new_cycle": wrapped,
            "cycle": self._pending["cycle"],
            "cursor_committed": False,
            "inventory_complete": inventory_complete,
            "inventory_error_codes": sorted(set(inventory_errors)),
            "inventory_error_count": (
                inventory.error_count + readme_error_count
            ),
            "eventual_full_coverage": inventory_complete,
            "does_not_store_absolute_paths": True,
        }
        return refs

    def commit(self) -> dict[str, Any]:
        if self._pending is None:
            raise RuntimeError("route1_source_cursor_commit_without_collection")
        pending = dict(self._pending)
        if not bool(pending.get("inventory_complete")):
            self.coverage["cursor_committed"] = False
            self.coverage["cursor_commit_reason"] = "inventory_incomplete"
            self._pending = None
            return dict(self.coverage)
        with self.state.store.lock():
            runtime = self.state.store.read_json(
                self.cursor_path,
                {"schema_version": ROUTE1_SOURCE_CURSOR_SCHEMA, "workspaces": {}},
            )
            self._validate_runtime(runtime)
            workspaces = dict(runtime.get("workspaces", {}))
            current = dict(workspaces.get(pending["workspace_id"], {}))
            if current and str(current.get("root_id", "")) != pending["root_id"]:
                current = {}
            if (
                int(current.get("generation", 0) or 0)
                != pending["expected_generation"]
                or str(current.get("last_source_display", ""))
                != pending["expected_cursor"]
            ):
                raise RuntimeError("route1_source_cursor_conflict")
            generation = pending["expected_generation"] + 1
            workspaces[pending["workspace_id"]] = {
                "workspace_id": pending["workspace_id"],
                "root_id": pending["root_id"],
                "generation": generation,
                "cycle": pending["cycle"],
                "last_source_display": pending["next_cursor"],
                "candidate_count": pending["candidate_count"],
                "inventory_digest": pending["inventory_digest"],
                "last_batch_count": pending["selected_count"],
                "has_more_in_cycle": pending["has_more"],
                "updated_at": now_iso(),
                "does_not_store_absolute_paths": True,
            }
            self.state.store.write_json(
                self.cursor_path,
                {
                    "schema_version": ROUTE1_SOURCE_CURSOR_SCHEMA,
                    "updated_at": now_iso(),
                    "workspaces": workspaces,
                    "does_not_store_absolute_paths": True,
                },
            )
        self.coverage["cursor_committed"] = True
        self.coverage["cursor_generation"] = generation
        self._pending = None
        return dict(self.coverage)

    def _read_cursor(
        self,
        workspace_id: str,
        root_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with self.state.store.lock():
            runtime = self.state.store.read_json(
                self.cursor_path,
                {"schema_version": ROUTE1_SOURCE_CURSOR_SCHEMA, "workspaces": {}},
            )
            self._validate_runtime(runtime)
            entry = dict(runtime.get("workspaces", {}).get(workspace_id, {}))
        if entry and str(entry.get("root_id", "")) != root_id:
            entry = {}
        return runtime, entry

    @staticmethod
    def _validate_runtime(runtime: dict[str, Any]) -> None:
        if str(runtime.get("schema_version", "")) != ROUTE1_SOURCE_CURSOR_SCHEMA:
            raise RuntimeError("route1_source_cursor_schema_reset_required")

    def _source_ref(self, path: Path, root: Path, identity: Identity, is_readme_hint: bool) -> SourceRef:
        rel = display_path(path, root)
        resource_type = "readme_hint" if is_readme_hint else resource_type_for_path(path, rel)
        material_type = material_type_for_resource(resource_type)
        return SourceRef(
            source_type="local_file",
            uri=str(path.resolve()),
            source_display=rel,
            owner_user_id=identity.user_id,
            access_status="readable_now",
            metadata={
                "resource_type": resource_type,
                "material_type": material_type,
                "route_scope": "project_context_assets",
            },
        )


def material_type_for_resource(resource_type: str) -> str:
    if resource_type == "readme_hint":
        return "project_identity_material"
    if "skill" in resource_type:
        return "project_skill_candidate"
    if "workflow" in resource_type:
        return "project_workflow_candidate"
    if resource_type in {"agent_asset", "claude_agent", "claude_command"}:
        return "project_agent_asset_candidate"
    if "tool" in resource_type:
        return "project_tooling_candidate"
    return "project_rule_candidate"


def find_root_readme(root: Path) -> Path | None:
    for name in ["README.md", "readme.md", "Readme.md"]:
        path = root / name
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISREG(mode):
            return path
    return None


def source_order_key(source_display: str) -> tuple[str, str]:
    value = str(source_display)
    return value.casefold(), value
