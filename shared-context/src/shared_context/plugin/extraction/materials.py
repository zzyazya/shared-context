from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Iterator

from ...contracts.models import Identity, LocalPolicies, WorkspaceRecord
from ...contracts.config import llm_budget_config, load_runtime_config
from ...contracts.policy import PolicyError, PolicyGate
from ...contracts.utils import now_iso, stable_id
from ..artifact_registry import ArtifactStableReadError, stable_full_file_snapshot
from ..plugin_llm import (
    LocalExtractionHints,
    build_local_extraction_hints,
    build_local_extraction_hints_batch,
    extract_existing_description,
    local_extraction_contract_id,
    route1_llm_batch_size,
)
from ...contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..source_reader import contains_secret
from ..source_reader import intents_for_resource, tags_for_resource, title_for_path
from ..state import LocalState
from .models import Material, MaterialBundle, SourceRef


ROUTE1_EXTRACTION_CACHE_SCHEMA = "route1_extraction_cache.v1"
_DEFAULT_SINGLE_HINTS_BUILDER = build_local_extraction_hints
_RETRYABLE_HINT_STATUSES = frozenset(
    {"plugin_llm_failed_fallback", "plugin_llm_backoff_fallback"}
)


class WorkspaceMaterialBuilder:
    def __init__(self, policies: LocalPolicies, state: LocalState):
        self.policies = policies
        self.gate = PolicyGate(policies)
        self.paths = state.paths
        self.cache = Route1ExtractionCache(state.paths.cache)

    def build(
        self,
        event_type: str,
        refs: list[SourceRef],
        workspace: WorkspaceRecord,
        identity: Identity,
        *,
        source_event: str,
        lease_check: Callable[[], None] | None = None,
    ) -> MaterialBundle:
        check = lease_check or (lambda: None)
        materials: list[Material] = []
        root = Path(workspace.root_path).resolve()
        contract_id = local_extraction_contract_id(
            excerpt_limit=min(6000, int(self.policies.max_read_bytes)),
        )
        now_epoch = int(time.time())
        force_provider_retry = source_event == "explicit_refresh"
        llm_budget = llm_budget_config(load_runtime_config(self.paths))
        llm_attempt_limit = int(llm_budget["route1_calls_per_pass"])
        llm_limits_enabled = bool(llm_budget["enabled"])
        llm_budget_total = route1_llm_time_budget_seconds()
        llm_deadline = time.monotonic() + llm_budget_total
        llm_min_remaining_seconds = min(6.0, llm_budget_total * 0.25)
        defer_interactive_llm = source_event not in {
            "agent_window_long_silence_observed",
            "service_reconcile",
            "explicit_refresh",
            "index_workspace",
        }
        provider = self.cache.provider_state(contract_id)
        provider_blocked = (
            int(provider.get("retry_at", 0) or 0) > now_epoch
            and not force_provider_retry
        )
        cache_hits = 0
        llm_attempts = 0
        circuit_skips = 0
        budget_deferrals = 0
        batch_size = route1_llm_batch_size()
        staged_entries: list[dict[str, Any]] = []
        pending_llm_indices: list[int] = []

        for ref in refs:
            check()
            path = Path(ref.uri)
            try:
                self.gate.validate_local_path(path, roots=[root], workspace=workspace)
                source_version, excerpt = stable_full_file_snapshot(
                    path,
                    self.policies.max_read_bytes,
                    cancel_check=check,
                )
                text = excerpt.decode("utf-8", errors="replace")
                content_hash = source_version.full_content_digest
                access_status = "readable_now"
                risk_flags = [
                    "sensitive_content_detected"
                ] if contains_secret(text) else []
            except (OSError, UnicodeError, PolicyError, ArtifactStableReadError) as exc:
                text = ""
                source_version = None
                content_hash = stable_id(
                    "unreadable",
                    f"{ref.uri}:{type(exc).__name__}:{exc}",
                )
                access_status = "forbidden"
                risk_flags = [str(exc)]
            resource_type = str(
                ref.metadata.get("resource_type", "context_asset")
            )
            local_hints = None
            cache_status = "not_applicable"
            entry: dict[str, Any] = {
                "ref": ref,
                "path": path,
                "text": text,
                "source_version": source_version,
                "content_hash": content_hash,
                "access_status": access_status,
                "risk_flags": risk_flags,
                "resource_type": resource_type,
                "local_hints": local_hints,
                "cache_status": cache_status,
                "source_identity": "",
                "cached": None,
            }
            if access_status == "readable_now" and not risk_flags:
                source_identity = stable_id(
                    "route1_source",
                    (
                        f"{identity.user_id}:{identity.local_device_id}:"
                        f"{workspace.workspace_id}:{ref.source_type}:"
                        f"{ref.source_display}"
                    ),
                )
                entry["source_identity"] = source_identity
                cached = self.cache.get_exact(
                    source_identity=source_identity,
                    content_digest=content_hash,
                    resource_type=resource_type,
                    source_display=ref.source_display,
                    contract_id=contract_id,
                )
                entry["cached"] = cached
                retry_due = bool(
                    cached
                    and cached["hints"].status in _RETRYABLE_HINT_STATUSES
                    and (
                        force_provider_retry
                        or int(cached.get("retry_at", 0) or 0) <= now_epoch
                    )
                )
                if cached is not None and not retry_due:
                    entry["local_hints"] = cached["hints"]
                    entry["cache_status"] = "exact_hit"
                    cache_hits += 1
                elif extract_existing_description(text):
                    entry["local_hints"] = build_local_extraction_hints(
                        title=title_for_path(path, text),
                        text=text,
                        resource_type=resource_type,
                        source_display=ref.source_display,
                        deterministic_tags=tags_for_resource(
                            resource_type,
                            ref.source_display,
                        ),
                        deterministic_intents=intents_for_resource(resource_type),
                        allow_llm=False,
                    )
                    self.cache.put(
                        source_identity=source_identity,
                        content_digest=content_hash,
                        resource_type=resource_type,
                        source_display=ref.source_display,
                        contract_id=contract_id,
                        hints=entry["local_hints"],
                        attempt_count=0,
                        last_error_class="",
                        retry_at=0,
                    )
                    entry["cache_status"] = "fresh_analysis_written"
                else:
                    pending_llm_indices.append(len(staged_entries))
            staged_entries.append(entry)

        # Enrich uncached, description-less files in batches when >= 2 files need LLM.
        use_batch_builder = (
            batch_size > 1
            and build_local_extraction_hints is _DEFAULT_SINGLE_HINTS_BUILDER
        )
        cursor = 0
        while cursor < len(pending_llm_indices):
            check()
            remaining_llm_seconds = max(0.0, llm_deadline - time.monotonic())
            cycle_budget_blocked = bool(
                defer_interactive_llm
                or (llm_limits_enabled and llm_attempts >= llm_attempt_limit)
                or remaining_llm_seconds < llm_min_remaining_seconds
            )
            allow_llm = not provider_blocked and not cycle_budget_blocked
            if (
                not allow_llm
                or not use_batch_builder
                or (len(pending_llm_indices) - cursor) == 1
            ):
                chunk_indices = [pending_llm_indices[cursor]]
                cursor += 1
            else:
                chunk_indices = pending_llm_indices[cursor : cursor + batch_size]
                cursor += len(chunk_indices)

            if cycle_budget_blocked:
                budget_deferrals += len(chunk_indices)

            skip_reason = (
                "plugin_llm_provider_retry_backoff"
                if provider_blocked
                else "interactive_event_llm_deferred_to_background"
                if defer_interactive_llm
                else "route1_llm_cycle_budget_exhausted"
                if cycle_budget_blocked
                else ""
            )
            if len(chunk_indices) == 1:
                idx = chunk_indices[0]
                entry = staged_entries[idx]
                hints_list = [
                    build_local_extraction_hints(
                        title=title_for_path(entry["path"], entry["text"]),
                        text=entry["text"],
                        resource_type=entry["resource_type"],
                        source_display=entry["ref"].source_display,
                        deterministic_tags=tags_for_resource(
                            entry["resource_type"],
                            entry["ref"].source_display,
                        ),
                        deterministic_intents=intents_for_resource(
                            entry["resource_type"]
                        ),
                        allow_llm=allow_llm,
                        llm_timeout_seconds=(
                            remaining_llm_seconds if allow_llm else None
                        ),
                        llm_skip_reason=skip_reason,
                    )
                ]
            else:
                batch_inputs = [
                    {
                        "title": title_for_path(
                            staged_entries[idx]["path"],
                            staged_entries[idx]["text"],
                        ),
                        "text": staged_entries[idx]["text"],
                        "resource_type": staged_entries[idx]["resource_type"],
                        "source_display": staged_entries[idx]["ref"].source_display,
                        "deterministic_tags": tags_for_resource(
                            staged_entries[idx]["resource_type"],
                            staged_entries[idx]["ref"].source_display,
                        ),
                        "deterministic_intents": intents_for_resource(
                            staged_entries[idx]["resource_type"]
                        ),
                    }
                    for idx in chunk_indices
                ]
                hints_list = build_local_extraction_hints_batch(
                    batch_inputs,
                    allow_llm=allow_llm,
                    llm_skip_reason=skip_reason,
                    llm_timeout_seconds=(
                        remaining_llm_seconds if allow_llm else None
                    ),
                )
            check()
            if any(
                h.status in {"plugin_llm_applied", "plugin_llm_failed_fallback"}
                for h in hints_list
            ):
                llm_attempts += 1
            batch_failed_reason = ""
            batch_applied = False
            for idx, local_hints in zip(chunk_indices, hints_list):
                entry = staged_entries[idx]
                entry["local_hints"] = local_hints
                cached = entry["cached"]
                if local_hints.status == "plugin_llm_failed_fallback":
                    source_attempt = int(
                        cached.get("attempt_count", 0) if cached else 0
                    ) + 1
                    retry_at = now_epoch + extraction_retry_delay(source_attempt)
                    self.cache.put(
                        source_identity=entry["source_identity"],
                        content_digest=entry["content_hash"],
                        resource_type=entry["resource_type"],
                        source_display=entry["ref"].source_display,
                        contract_id=contract_id,
                        hints=local_hints,
                        attempt_count=source_attempt,
                        last_error_class=local_hints.reason[:240],
                        retry_at=retry_at,
                    )
                    batch_failed_reason = batch_failed_reason or local_hints.reason
                    entry["cache_status"] = "failure_backoff_written"
                elif local_hints.status == "plugin_llm_backoff_fallback":
                    circuit_skips += 1
                    retry_at = max(
                        now_epoch + 30,
                        int(provider.get("retry_at", 0) or 0),
                    )
                    self.cache.put(
                        source_identity=entry["source_identity"],
                        content_digest=entry["content_hash"],
                        resource_type=entry["resource_type"],
                        source_display=entry["ref"].source_display,
                        contract_id=contract_id,
                        hints=local_hints,
                        attempt_count=int(
                            cached.get("attempt_count", 0) if cached else 0
                        ),
                        last_error_class=str(
                            provider.get("last_error_class", "provider_backoff")
                        ),
                        retry_at=retry_at,
                    )
                    entry["cache_status"] = "provider_circuit_fallback_written"
                else:
                    self.cache.put(
                        source_identity=entry["source_identity"],
                        content_digest=entry["content_hash"],
                        resource_type=entry["resource_type"],
                        source_display=entry["ref"].source_display,
                        contract_id=contract_id,
                        hints=local_hints,
                        attempt_count=0,
                        last_error_class="",
                        retry_at=0,
                    )
                    if local_hints.status == "plugin_llm_applied":
                        batch_applied = True
                    entry["cache_status"] = "fresh_analysis_written"
            if batch_applied and not batch_failed_reason:
                self.cache.clear_provider_failure(contract_id)
                provider = {}
            elif batch_failed_reason and not batch_applied:
                provider = self.cache.record_provider_failure(
                    contract_id,
                    batch_failed_reason,
                    now_epoch,
                )
                provider_blocked = True

        for entry in staged_entries:
            ref = entry["ref"]
            content_hash = entry["content_hash"]
            materials.append(
                Material(
                    material_id=stable_id(
                        "mat",
                        f"{event_type}:{ref.uri}:{content_hash}",
                    ),
                    material_type=str(
                        ref.metadata.get("material_type")
                        or "project_rule_candidate"
                    ),
                    source_ref=ref,
                    content_hash=content_hash,
                    text=entry["text"],
                    source_version=entry["source_version"],
                    access_status=entry["access_status"],
                    metadata={
                        "resource_type": entry["resource_type"],
                        "risk_flags": entry["risk_flags"],
                        "text_size": len(entry["text"]),
                        "local_extraction_hints": entry["local_hints"],
                        "extraction_cache_status": entry["cache_status"],
                        "extraction_contract_id": contract_id,
                    },
                )
            )
        return MaterialBundle(
            event_type=event_type,
            materials=materials,
            extraction_cache_hits=cache_hits,
            extraction_llm_attempts=llm_attempts,
            extraction_provider_circuit_skips=circuit_skips,
            extraction_budget_deferrals=budget_deferrals,
        )


class Route1ExtractionCache:
    def __init__(self, cache_root: Path):
        self.db_path = Path(cache_root) / "route1-extraction-cache.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return open_runtime_sqlite(self.db_path)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with runtime_sqlite_transaction(self.db_path) as db:
            yield db

    def _initialize(self) -> None:
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=(
                """CREATE TABLE IF NOT EXISTS cache_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS extraction_cache (
                    source_identity TEXT PRIMARY KEY,
                    content_digest TEXT NOT NULL,
                    resource_type TEXT NOT NULL,
                    source_display TEXT NOT NULL,
                    contract_id TEXT NOT NULL,
                    hints_json TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL,
                    last_error_class TEXT NOT NULL,
                    retry_at INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS provider_backoff (
                    contract_id TEXT PRIMARY KEY,
                    attempt_count INTEGER NOT NULL,
                    last_error_class TEXT NOT NULL,
                    retry_at INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                )""",
            ),
            meta_table="cache_meta",
            schema_version=ROUTE1_EXTRACTION_CACHE_SCHEMA,
            reset_required_error="route1_extraction_cache_schema_reset_required",
        )

    def get_exact(
        self,
        *,
        source_identity: str,
        content_digest: str,
        resource_type: str,
        source_display: str,
        contract_id: str,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM extraction_cache WHERE source_identity=?",
                (source_identity,),
            ).fetchone()
            if row is None or any(
                (
                    str(row["content_digest"]) != content_digest,
                    str(row["resource_type"]) != resource_type,
                    str(row["source_display"]) != source_display,
                    str(row["contract_id"]) != contract_id,
                )
            ):
                return None
            try:
                hints = LocalExtractionHints.from_cache_payload(
                    json.loads(str(row["hints_json"]))
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                return None
            return {
                "hints": hints,
                "attempt_count": int(row["attempt_count"]),
                "last_error_class": str(row["last_error_class"]),
                "retry_at": int(row["retry_at"]),
            }

    def put(
        self,
        *,
        source_identity: str,
        content_digest: str,
        resource_type: str,
        source_display: str,
        contract_id: str,
        hints: LocalExtractionHints,
        attempt_count: int,
        last_error_class: str,
        retry_at: int,
    ) -> None:
        with self._transaction() as db:
            db.execute(
                """
                INSERT INTO extraction_cache(
                    source_identity, content_digest, resource_type,
                    source_display, contract_id, hints_json, attempt_count,
                    last_error_class, retry_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_identity) DO UPDATE SET
                    content_digest=excluded.content_digest,
                    resource_type=excluded.resource_type,
                    source_display=excluded.source_display,
                    contract_id=excluded.contract_id,
                    hints_json=excluded.hints_json,
                    attempt_count=excluded.attempt_count,
                    last_error_class=excluded.last_error_class,
                    retry_at=excluded.retry_at,
                    updated_at=excluded.updated_at
                """,
                (
                    source_identity,
                    content_digest,
                    resource_type,
                    source_display,
                    contract_id,
                    json.dumps(
                        hints.cache_payload(),
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    max(0, int(attempt_count)),
                    str(last_error_class)[:240],
                    max(0, int(retry_at)),
                    now_iso(),
                ),
            )

    def provider_state(self, contract_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM provider_backoff WHERE contract_id=?",
                (contract_id,),
            ).fetchone()
            return dict(row) if row is not None else {}

    def record_provider_failure(
        self,
        contract_id: str,
        error: str,
        now_epoch: int,
    ) -> dict[str, Any]:
        with self._transaction() as db:
            current = db.execute(
                "SELECT * FROM provider_backoff WHERE contract_id=?",
                (contract_id,),
            ).fetchone()
            attempt_count = int(current["attempt_count"] if current else 0) + 1
            retry_at = int(now_epoch) + extraction_retry_delay(attempt_count)
            db.execute(
                """
                INSERT INTO provider_backoff(
                    contract_id, attempt_count, last_error_class, retry_at,
                    updated_at
                ) VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(contract_id) DO UPDATE SET
                    attempt_count=excluded.attempt_count,
                    last_error_class=excluded.last_error_class,
                    retry_at=excluded.retry_at,
                    updated_at=excluded.updated_at
                """,
                (
                    contract_id,
                    attempt_count,
                    str(error)[:240],
                    retry_at,
                    now_iso(),
                ),
            )
        return {
            "contract_id": contract_id,
            "attempt_count": attempt_count,
            "last_error_class": str(error)[:240],
            "retry_at": retry_at,
        }

    def clear_provider_failure(self, contract_id: str) -> None:
        with self._transaction() as db:
            db.execute(
                "DELETE FROM provider_backoff WHERE contract_id=?",
                (contract_id,),
            )


def extraction_retry_delay(attempt_count: int) -> int:
    return min(3600, 60 * (2 ** min(max(0, int(attempt_count) - 1), 6)))


def route1_llm_attempt_limit() -> int:
    try:
        configured = int(
            os.environ.get("SHARED_CONTEXT_ROUTE1_LLM_ATTEMPTS_PER_PASS", "8")
        )
    except ValueError:
        configured = 8
    return max(1, min(32, configured))


def route1_llm_time_budget_seconds() -> float:
    try:
        configured = float(
            os.environ.get("SHARED_CONTEXT_ROUTE1_LLM_TIME_BUDGET_SECONDS", "45")
        )
    except ValueError:
        configured = 45.0
    return max(1.0, min(120.0, configured))


__all__ = [
    "ROUTE1_EXTRACTION_CACHE_SCHEMA",
    "Route1ExtractionCache",
    "WorkspaceMaterialBuilder",
    "extraction_retry_delay",
    "route1_llm_attempt_limit",
    "route1_llm_time_budget_seconds",
]
