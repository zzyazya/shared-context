from __future__ import annotations

from datetime import datetime, timezone
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from ..agent_identity import canonical_agent_name
from ..contracts.models import WorkspaceRecord
from ..contracts.utils import now_iso, sha256_file, stable_id
from .state import LocalState


ARTIFACT_INBOX_SCHEMA_VERSION = "artifact_inbox.v1"
DESIGN_DOCUMENT_SUFFIXES = frozenset({".md", ".mdc"})
ARTIFACT_INBOX_MAX_ITEMS = 5000
ARTIFACT_CONTRACT_MAX_ATTEMPTS = 3
ARTIFACT_RUNNING_STALE_SECONDS = 900


class ArtifactInbox:
    """Durable local queue of Agent-observed document paths; it never stores file content."""

    def __init__(self, state: LocalState):
        self.state = state
        self.store = state.store
        self.index_path = state.paths.artifact_inbox_index
        self.journal_path = state.paths.artifact_inbox_journal

    def capture_path(
        self,
        workspace: WorkspaceRecord,
        file_path: str,
        *,
        agent_name: str,
        provenance: str,
        change_kind: str = "unknown",
        observed_at: str = "",
        window_id_hash: str = "",
        session_id_hash: str = "",
        coverage: str = "direct_hook",
    ) -> dict[str, Any]:
        relative = safe_workspace_relative_path(workspace, file_path)
        if not relative:
            return {"status": "rejected", "reason": "path_outside_workspace_or_invalid"}
        return self.capture_relative(
            workspace,
            relative,
            agent_name=agent_name,
            provenance=provenance,
            change_kind=change_kind,
            observed_at=observed_at,
            window_id_hash=window_id_hash,
            session_id_hash=session_id_hash,
            coverage=coverage,
        )

    def capture_relative(
        self,
        workspace: WorkspaceRecord,
        relative_path: str,
        *,
        agent_name: str,
        provenance: str,
        change_kind: str = "unknown",
        observed_at: str = "",
        window_id_hash: str = "",
        session_id_hash: str = "",
        coverage: str = "direct_hook",
    ) -> dict[str, Any]:
        relative = safe_workspace_relative_path(workspace, relative_path)
        if not relative:
            return {"status": "rejected", "reason": "path_outside_workspace_or_invalid"}
        suffix = Path(relative).suffix.lower()
        if suffix not in DESIGN_DOCUMENT_SUFFIXES:
            return {"status": "rejected", "reason": "unsupported_suffix", "relative_path": relative}
        root = Path(workspace.root_path).resolve()
        local_path = (root / Path(relative)).resolve()
        exists = local_path.is_file()
        stat = local_path.stat() if exists else None
        observed_content_hash = ""
        if exists:
            try:
                observed_content_hash = sha256_file(local_path, self.state.get_policies().max_read_bytes)
            except OSError:
                observed_content_hash = ""
        normalized_change = normalize_change_kind(change_kind, exists)
        source_fingerprint = stable_id(
            "artifact_observation",
            f"{workspace.workspace_id}:{relative.casefold()}:{exists}:{observed_content_hash}",
        )
        observation_id = stable_id("artifact", f"{workspace.workspace_id}:{relative.casefold()}")
        observed = observed_at or now_iso()
        with self.store.lock():
            data = self.store.read_json(
                self.index_path,
                {"schema_version": ARTIFACT_INBOX_SCHEMA_VERSION, "items": {}},
            )
            items = dict(data.get("items", {}))
            current = dict(items.get(observation_id, {}))
            if (
                bool(current.get("file_exists")) == exists
                and str(current.get("observed_content_hash", ""))
                == observed_content_hash
                and current.get("status")
                in {"pending", "running", "completed", "retryable", "failed"}
            ):
                return {
                    "status": "duplicate",
                    "observation_id": observation_id,
                    "relative_path": relative,
                    "sequence": int(current.get("sequence", 0) or 0),
                }
            sequence = int(current.get("sequence", 0) or 0) + 1
            record = {
                "schema_version": ARTIFACT_INBOX_SCHEMA_VERSION,
                "observation_id": observation_id,
                "workspace_id": workspace.workspace_id,
                "relative_path": relative,
                "file_suffix": suffix,
                "change_kind": normalized_change,
                "file_exists": exists,
                "size_bytes": int(stat.st_size if stat else 0),
                "mtime_ns": int(stat.st_mtime_ns if stat else 0),
                "observed_content_hash": observed_content_hash,
                "source_fingerprint": source_fingerprint,
                "agent_name": canonical_agent_name(agent_name)[:80],
                "provenance": str(provenance)[:80],
                "coverage": str(coverage)[:80],
                "window_id_hash": str(window_id_hash)[:160],
                "session_id_hash": str(session_id_hash)[:160],
                "observed_at": observed,
                "sequence": sequence,
                "status": "pending",
                "attempts": 0,
                "not_before_epoch": 0,
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "raw_file_content_stored": False,
                "patch_content_stored": False,
                "absolute_path_stored": False,
                "central_publish_forbidden": True,
            }
            items[observation_id] = record
            if len(items) > ARTIFACT_INBOX_MAX_ITEMS:
                items = trim_artifact_items(items, ARTIFACT_INBOX_MAX_ITEMS)
            self.store.write_json(
                self.index_path,
                {
                    "schema_version": ARTIFACT_INBOX_SCHEMA_VERSION,
                    "updated_at": now_iso(),
                    "items": items,
                    "raw_file_content_stored": False,
                    "absolute_paths_stored": False,
                },
            )
            self.store.append_jsonl(self.journal_path, journal_record(record, "captured"))
        return {
            "status": "captured",
            "observation_id": observation_id,
            "relative_path": relative,
            "sequence": sequence,
            "change_kind": normalized_change,
        }

    def capture_observations(
        self,
        workspace: WorkspaceRecord,
        observations: Iterable[dict[str, Any]],
        *,
        default_agent_name: str = "unknown",
        default_provenance: str = "agent_history",
        coverage: str = "history_backfill",
    ) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        for item in observations:
            relative = str(item.get("relative_path") or item.get("file_path") or item.get("path") or "")
            if not relative:
                continue
            results.append(
                self.capture_relative(
                    workspace,
                    relative,
                    agent_name=str(item.get("agent_name") or default_agent_name),
                    provenance=str(item.get("provenance") or default_provenance),
                    change_kind=str(item.get("change_kind") or "unknown"),
                    observed_at=str(item.get("observed_at") or ""),
                    window_id_hash=str(item.get("window_id_hash") or ""),
                    session_id_hash=str(item.get("session_id_hash") or ""),
                    coverage=str(item.get("coverage") or coverage),
                )
            )
        return {
            "status": "ok",
            "captured_count": sum(item.get("status") == "captured" for item in results),
            "duplicate_count": sum(item.get("status") == "duplicate" for item in results),
            "rejected_count": sum(item.get("status") == "rejected" for item in results),
            "results": results,
        }

    def reclaim_stale_running(
        self,
        workspace_id: str = "",
        *,
        stale_seconds: int = ARTIFACT_RUNNING_STALE_SECONDS,
    ) -> int:
        """Reset abandoned ``running`` observations back to ``retryable``.

        If a Sidecar restarts or crashes mid-batch, claimed observations would
        otherwise stay stuck in ``running`` forever.  Reclaiming does not burn
        a contract retry attempt.
        """

        now_epoch = int(time.time())
        threshold = max(1, int(stale_seconds))
        reclaimed: list[dict[str, Any]] = []
        with self.store.lock():
            data = self.store.read_json(
                self.index_path,
                {"schema_version": ARTIFACT_INBOX_SCHEMA_VERSION, "items": {}},
            )
            items = dict(data.get("items", {}))
            for observation_id, item_value in items.items():
                item = dict(item_value)
                if (
                    workspace_id
                    and item.get("workspace_id") != workspace_id
                ):
                    continue
                if not is_stale_running_item(item, now_epoch, threshold):
                    continue
                item.update(
                    {
                        "status": "retryable",
                        "attempts": max(0, int(item.get("attempts", 0) or 0) - 1),
                        "not_before_epoch": 0,
                        "claimed_at_epoch": 0,
                        "last_error": "stale_running_reclaimed",
                        "updated_at": now_iso(),
                    }
                )
                items[str(observation_id)] = item
                reclaimed.append(item)
            if reclaimed:
                self.store.write_json(
                    self.index_path,
                    {**data, "updated_at": now_iso(), "items": items},
                )
                for item in reclaimed:
                    self.store.append_jsonl(
                        self.journal_path,
                        journal_record(item, "reclaimed"),
                    )
        return len(reclaimed)

    def claim(self, workspace_id: str, limit: int = 8) -> list[dict[str, Any]]:
        now_epoch = int(time.time())
        with self.store.lock():
            data = self.store.read_json(self.index_path, {"schema_version": ARTIFACT_INBOX_SCHEMA_VERSION, "items": {}})
            items = dict(data.get("items", {}))
            reclaimed: list[dict[str, Any]] = []
            for observation_id, item_value in list(items.items()):
                item = dict(item_value)
                if item.get("workspace_id") != workspace_id:
                    continue
                if not is_stale_running_item(
                    item, now_epoch, ARTIFACT_RUNNING_STALE_SECONDS
                ):
                    continue
                item.update(
                    {
                        "status": "retryable",
                        "attempts": max(0, int(item.get("attempts", 0) or 0) - 1),
                        "not_before_epoch": 0,
                        "claimed_at_epoch": 0,
                        "last_error": "stale_running_reclaimed",
                        "updated_at": now_iso(),
                    }
                )
                items[str(observation_id)] = item
                reclaimed.append(item)
            candidates = [
                dict(item)
                for item in items.values()
                if item.get("workspace_id") == workspace_id
                and item.get("status") in {"pending", "retryable"}
                and int(item.get("not_before_epoch", 0) or 0) <= now_epoch
            ]
            candidates.sort(key=lambda item: (str(item.get("observed_at", "")), int(item.get("sequence", 0) or 0)))
            claimed: list[dict[str, Any]] = []
            for item in candidates[: max(1, min(50, int(limit or 8)))]:
                item["status"] = "running"
                item["attempts"] = int(item.get("attempts", 0) or 0) + 1
                item["claim_sequence"] = int(item.get("sequence", 0) or 0)
                item["claimed_at_epoch"] = now_epoch
                item["updated_at"] = now_iso()
                items[str(item["observation_id"])] = item
                claimed.append(dict(item))
            if claimed or reclaimed:
                self.store.write_json(self.index_path, {**data, "updated_at": now_iso(), "items": items})
                for item in reclaimed:
                    self.store.append_jsonl(
                        self.journal_path,
                        journal_record(item, "reclaimed"),
                    )
        return claimed

    def complete(self, observation: dict[str, Any], result: dict[str, Any]) -> None:
        self._finish(observation, "completed", result=result)

    def retry(self, observation: dict[str, Any], reason: str) -> None:
        attempts = int(observation.get("attempts", 1) or 1)
        delay = min(3600, 30 * (2 ** min(6, max(0, attempts - 1))))
        self._finish(
            observation,
            "retryable",
            reason=reason[:500],
            not_before_epoch=int(time.time()) + delay,
        )

    def retry_contract_or_fail(
        self,
        observation: dict[str, Any],
        reason: str,
        *,
        max_attempts: int = ARTIFACT_CONTRACT_MAX_ATTEMPTS,
    ) -> str:
        """Retry a model-contract failure a bounded number of times."""

        attempts = int(observation.get("attempts", 1) or 1)
        if attempts >= max(1, int(max_attempts)):
            self.fail(observation, reason)
            return "failed"
        self.retry(observation, reason)
        return "retryable"

    def fail(self, observation: dict[str, Any], reason: str) -> None:
        self._finish(
            observation,
            "failed",
            reason=reason[:500],
            not_before_epoch=0,
        )

    def fail_exhausted_retryables(
        self,
        workspace_id: str,
        *,
        transient_reason: Callable[[str], bool],
        max_attempts: int = ARTIFACT_CONTRACT_MAX_ATTEMPTS,
    ) -> int:
        """Stop persisted contract failures before making another LLM call."""

        failed: list[dict[str, Any]] = []
        threshold = max(1, int(max_attempts))
        with self.store.lock():
            data = self.store.read_json(
                self.index_path,
                {"schema_version": ARTIFACT_INBOX_SCHEMA_VERSION, "items": {}},
            )
            items = dict(data.get("items", {}))
            for observation_id, item_value in items.items():
                item = dict(item_value)
                reason = str(item.get("last_error", ""))
                if (
                    item.get("workspace_id") != workspace_id
                    or item.get("status") != "retryable"
                    or int(item.get("attempts", 0) or 0) < threshold
                    or not reason
                    or transient_reason(reason)
                ):
                    continue
                item.update(
                    {
                        "status": "failed",
                        "not_before_epoch": 0,
                        "updated_at": now_iso(),
                    }
                )
                items[str(observation_id)] = item
                failed.append(item)
            if failed:
                self.store.write_json(
                    self.index_path,
                    {**data, "updated_at": now_iso(), "items": items},
                )
                for item in failed:
                    self.store.append_jsonl(
                        self.journal_path,
                        journal_record(item, "failed"),
                    )
        return len(failed)

    def continue_later(
        self,
        observation: dict[str, Any],
        *,
        delay_seconds: int = 1,
    ) -> None:
        """Release unstarted work without recording a failed attempt."""

        self._finish(
            observation,
            "pending",
            reason="",
            not_before_epoch=(
                int(time.time()) + max(1, int(delay_seconds))
            ),
        )

    def _finish(
        self,
        observation: dict[str, Any],
        status: str,
        *,
        result: dict[str, Any] | None = None,
        reason: str = "",
        not_before_epoch: int = 0,
    ) -> None:
        observation_id = str(observation.get("observation_id", ""))
        claim_sequence = int(observation.get("claim_sequence", observation.get("sequence", 0)) or 0)
        with self.store.lock():
            data = self.store.read_json(self.index_path, {"schema_version": ARTIFACT_INBOX_SCHEMA_VERSION, "items": {}})
            items = dict(data.get("items", {}))
            current = dict(items.get(observation_id, {}))
            if int(current.get("sequence", 0) or 0) != claim_sequence:
                return
            current.update(
                {
                    "status": status,
                    "not_before_epoch": not_before_epoch,
                    "claimed_at_epoch": 0,
                    "last_error": reason,
                    "updated_at": now_iso(),
                }
            )
            if result is not None:
                current["result"] = safe_result(result)
            items[observation_id] = current
            self.store.write_json(self.index_path, {**data, "updated_at": now_iso(), "items": items})
            self.store.append_jsonl(self.journal_path, journal_record(current, status))

    def pending_count(self, workspace_id: str = "") -> int:
        data = self.store.read_json(self.index_path, {"items": {}})
        return len(
            [
                item
                for item in data.get("items", {}).values()
                if (not workspace_id or item.get("workspace_id") == workspace_id)
                and item.get("status") in {"pending", "running", "retryable"}
            ]
        )

    def runnable_count(self, workspace_id: str = "") -> int:
        now_epoch = int(time.time())
        data = self.store.read_json(self.index_path, {"items": {}})
        return len(
            [
                item
                for item in data.get("items", {}).values()
                if (not workspace_id or item.get("workspace_id") == workspace_id)
                and (
                    (
                        item.get("status") in {"pending", "retryable"}
                        and int(item.get("not_before_epoch", 0) or 0) <= now_epoch
                    )
                    or is_stale_running_item(
                        item, now_epoch, ARTIFACT_RUNNING_STALE_SECONDS
                    )
                )
            ]
        )

    def failed_count(self, workspace_id: str = "") -> int:
        data = self.store.read_json(self.index_path, {"items": {}})
        return len(
            [
                item
                for item in data.get("items", {}).values()
                if (not workspace_id or item.get("workspace_id") == workspace_id)
                and item.get("status") == "failed"
            ]
        )


def is_stale_running_item(
    item: dict[str, Any],
    now_epoch: int,
    stale_seconds: int = ARTIFACT_RUNNING_STALE_SECONDS,
) -> bool:
    if item.get("status") != "running":
        return False
    claimed_at = int(item.get("claimed_at_epoch", 0) or 0)
    if claimed_at > 0:
        return (now_epoch - claimed_at) >= stale_seconds
    updated_raw = str(item.get("updated_at", "")).strip()
    if not updated_raw:
        return True
    try:
        parsed = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (now_epoch - int(parsed.timestamp())) >= stale_seconds
    except ValueError:
        return True


def safe_workspace_relative_path(workspace: WorkspaceRecord, raw_path: str) -> str:
    value = str(raw_path or "").strip().strip('"').strip("'")
    if not value or "\x00" in value:
        return ""
    root = Path(workspace.root_path).resolve()
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=False)
        relative = resolved.relative_to(root)
    except (OSError, ValueError):
        return ""
    normalized = relative.as_posix()
    if not normalized or normalized == "." or Path(normalized).suffix.lower() not in DESIGN_DOCUMENT_SUFFIXES:
        return ""
    return normalized[:1000]


def normalize_change_kind(value: str, exists: bool) -> str:
    normalized = str(value or "unknown").strip().lower()
    aliases = {"add": "created", "added": "created", "update": "modified", "updated": "modified", "delete": "deleted", "removed": "deleted"}
    normalized = aliases.get(normalized, normalized)
    if not exists:
        return "deleted"
    if normalized == "deleted":
        # Historical operations describe what happened then; the inbox must
        # govern the file state that exists now.
        return "modified"
    return normalized if normalized in {"created", "modified", "deleted", "unknown"} else "unknown"


def safe_result(result: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "status",
        "reason",
        "local_artifact_id",
        "artifact_command_id",
        "artifact_command_payload_hash",
        "artifact_command_status",
        "resource_type",
        "content_hash",
        "classification",
    }
    return {key: value for key, value in result.items() if key in allowed}


def journal_record(record: dict[str, Any], action: str) -> dict[str, Any]:
    return {
        "schema_version": ARTIFACT_INBOX_SCHEMA_VERSION,
        "observation_id": record.get("observation_id", ""),
        "workspace_id": record.get("workspace_id", ""),
        "relative_path": record.get("relative_path", ""),
        "change_kind": record.get("change_kind", "unknown"),
        "source_fingerprint": record.get("source_fingerprint", ""),
        "observed_content_hash": record.get("observed_content_hash", ""),
        "agent_name": record.get("agent_name", "unknown"),
        "provenance": record.get("provenance", ""),
        "coverage": record.get("coverage", ""),
        "sequence": int(record.get("sequence", 0) or 0),
        "action": action,
        "observed_at": record.get("observed_at", ""),
        "recorded_at": now_iso(),
        "raw_file_content_stored": False,
        "patch_content_stored": False,
        "absolute_path_stored": False,
    }


def trim_artifact_items(items: dict[str, dict[str, Any]], limit: int) -> dict[str, dict[str, Any]]:
    pending = {
        key: value
        for key, value in items.items()
        if value.get("status") in {"pending", "running", "retryable"}
    }
    completed = sorted(
        (
            (key, value)
            for key, value in items.items()
            if key not in pending
        ),
        key=lambda item: str(item[1].get("updated_at", "")),
        reverse=True,
    )
    result = dict(pending)
    for key, value in completed:
        if len(result) >= limit:
            break
        result[key] = value
    return result
