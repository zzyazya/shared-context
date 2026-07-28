from __future__ import annotations

from contextlib import closing
from pathlib import Path
import re
import sqlite3

import pytest

from shared_context.central.public_project_work import (
    PUBLIC_PROJECT_WORK_CONTROL_SCHEMA,
    PUBLIC_PROJECT_WORK_INDEX_SCHEMA,
    PUBLIC_PROJECT_WORK_PROJECTION_SCHEMA,
    PublicProjectWorkStore,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
    PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
    PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA,
    PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
    PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
)
from shared_context.plugin.public_project_work_progress.models import (
    ATTENTION_STATES,
    FINAL_SUBSCRIPTIONS,
)
from shared_context.plugin.public_project_work_progress.storage import (
    LOCAL_PROGRESS_SCHEMA_VERSION,
    PublicProjectWorkProgressStore,
)


SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src" / "shared_context"
PROGRESS_SOURCE_ROOT = SOURCE_ROOT / "plugin" / "public_project_work_progress"
PROGRESS_WIRING_FILES = (
    SOURCE_ROOT / "central" / "control_plane.py",
    SOURCE_ROOT / "central" / "generated_assets.py",
    SOURCE_ROOT / "central" / "http_server.py",
    SOURCE_ROOT / "mcp" / "server.py",
    SOURCE_ROOT / "plugin" / "central_client.py",
    SOURCE_ROOT / "plugin" / "conversation_runtime.py",
    SOURCE_ROOT / "plugin" / "default_routes.py",
    SOURCE_ROOT / "plugin" / "route_registry.py",
    SOURCE_ROOT / "plugin" / "sidecar.py",
)

RETIRED_IDENTIFIERS = {
    "progress_statistics",
    "public_project_task_progress",
    "progress_aggregate",
    "active_relevant",
    "work_item_status_reported",
    "work-package-contributions",
    "submit_public_project_work_observation_tool",
    "_submit_catalog_change",
    "_apply_catalog_patch_locked",
    "_set_participation_locked",
    "public_project_work_participation.v1",
}
COMPATIBILITY_PATTERNS = {
    "compatibility": re.compile(r"\bcompatibility\b", re.IGNORECASE),
    "legacy": re.compile(r"\blegacy\b", re.IGNORECASE),
    "migration": re.compile(r"\bmigration\b", re.IGNORECASE),
    "dual_write": re.compile(r"\bdual[-_ ]?write\b", re.IGNORECASE),
    "simplified": re.compile(r"\bsimplified\b", re.IGNORECASE),
    "feature_flag": re.compile(r"\bfeature[-_ ]?flag\b", re.IGNORECASE),
    "stub": re.compile(r"\bstub\b", re.IGNORECASE),
    "todo": re.compile(r"\btodo\b", re.IGNORECASE),
    "fixme": re.compile(r"\bfixme\b", re.IGNORECASE),
}


def progress_source_files() -> list[Path]:
    dedicated = [
        SOURCE_ROOT / "contracts" / "public_project_work.py",
        SOURCE_ROOT / "central" / "public_project_work.py",
        *PROGRESS_WIRING_FILES,
        *sorted(PROGRESS_SOURCE_ROOT.rglob("*.py")),
    ]
    assert all(path.is_file() for path in dedicated)
    return dedicated


def test_retired_progress_product_identifiers_are_absent_from_all_source() -> None:
    findings: list[str] = []
    for path in SOURCE_ROOT.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for identifier in RETIRED_IDENTIFIERS:
            if identifier in text:
                findings.append(f"{path.relative_to(SOURCE_ROOT)}:{identifier}")

    assert findings == []
    assert not (SOURCE_ROOT / "plugin" / "public_project_task_progress").exists()


def test_progress_implementation_contains_no_intermediate_or_compatibility_code() -> None:
    findings: list[str] = []
    schema_versions: set[str] = set()
    for path in progress_source_files():
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(SOURCE_ROOT)
        if ".v0" in text:
            findings.append(f"{relative}:.v0")
        for label, pattern in COMPATIBILITY_PATTERNS.items():
            if pattern.search(text):
                findings.append(f"{relative}:{label}")
        schema_versions.update(
            re.findall(r'"(public_project_work[^"\s]*\.v\d+)"', text)
        )

    assert findings == []
    assert schema_versions
    assert all(value.endswith(".v1") for value in schema_versions)


def test_only_the_final_route_contract_and_attention_model_are_exposed() -> None:
    assert PUBLIC_PROJECT_WORK_ROUTE_SCOPE == "public_project_work_progress"
    assert ATTENTION_STATES == {"hot", "warm", "cold"}
    assert FINAL_SUBSCRIPTIONS == {
        "workspace_enabled",
        "workspace_opened",
        "agent_session_started",
        "agent_user_input_observed",
        "agent_response_observed",
        "agent_turn_completed",
        "agent_conversation_compacting",
        "agent_conversation_compacted",
        "agent_session_ended",
        "agent_document_candidate_changed",
        "agent_window_long_silence_observed",
        "service_reconcile",
        "explicit_refresh",
    }

    assert {
        PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
        PUBLIC_PROJECT_WORK_CATALOG_PROPOSAL_SCHEMA,
        PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA,
        PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
        PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
        PUBLIC_PROJECT_WORK_CONTROL_SCHEMA,
        PUBLIC_PROJECT_WORK_INDEX_SCHEMA,
        PUBLIC_PROJECT_WORK_PROJECTION_SCHEMA,
        LOCAL_PROGRESS_SCHEMA_VERSION,
    } == {
        "public_project_work_observation.v1",
        "public_project_work_catalog_proposal.v1",
        "public_project_work_participation_command.v1",
        "public_project_work_selector.v1",
        "public_project_work_target_selector.v1",
        "public_project_work_control.v1",
        "public_project_work_index.v1",
        "public_project_work_projection.v1",
        "public_project_work_progress_local.v1",
    }


def test_progress_uses_only_the_final_central_and_local_sqlite_paths(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    central = PublicProjectWorkStore(paths)
    local = PublicProjectWorkProgressStore(paths)

    assert central.db_path == (
        paths.team_root
        / "transactions"
        / "public-project-work-progress"
        / "control.sqlite3"
    )
    assert local.db_path == (
        paths.runtime / "public-project-work-progress" / "control.sqlite3"
    )
    assert not list(local.runtime_root.glob("*.json"))
    assert not list(local.runtime_root.glob("*.jsonl"))

    local_storage_source = (
        PROGRESS_SOURCE_ROOT / "storage.py"
    ).read_text(encoding="utf-8")
    assert re.findall(r'["\'][^"\']+\.jsonl?["\']', local_storage_source) == []


def test_old_control_columns_are_rejected_before_current_indexes_run(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    created = PublicProjectWorkStore(paths)
    with closing(sqlite3.connect(created.db_path)) as db:
        db.execute("DROP INDEX contributions_package_current")
        db.execute(
            "ALTER TABLE contributions DROP COLUMN source_occurred_at_epoch"
        )
        db.commit()

    with pytest.raises(
        RuntimeError,
        match="^public_project_work_control_schema_reset_required$",
    ):
        PublicProjectWorkStore(paths)

    with closing(sqlite3.connect(created.db_path)) as db:
        contribution_columns = {
            str(row[1])
            for row in db.execute("PRAGMA table_info(contributions)")
        }
        current_index = db.execute(
            """SELECT name FROM sqlite_master
               WHERE type='index' AND name='contributions_package_current'"""
        ).fetchone()
    assert "source_occurred_at_epoch" not in contribution_columns
    assert current_index is None
