"""Crash-safe atomic commits for canonical generated-route assets.

This module owns the sole generated-asset commit journal and writes one
authoritative object format. Superseded stores are outside this runtime.
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from shared_context.contracts.sqlite_runtime import (
    ensure_runtime_sqlite_wal,
    open_runtime_sqlite,
    sqlite_schema_statements,
)
from shared_context.contracts.utils import now_iso


JOURNAL_SCHEMA_VERSION = 1
CONTROL_SCHEMA_VERSION = 1
MISSING_CONTENT_HASH = ""

FAULT_POINTS = (
    "before_stage",
    "after_object_staged",
    "before_prepared",
    "after_prepared",
    "after_before_images",
    "before_step_replace",
    "after_step_replace",
    "after_step_checkpoint",
    "before_control_commit",
    "after_control_commit",
    "before_cleanup",
    "after_cleanup",
)

_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,191}$")
_ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,95}$")
_SHA256_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")
_WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}"
    for prefix in ("COM", "LPT")
    for number in range(1, 10)
}
_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.RLock] = {}


def _process_lock_for(path: Path) -> threading.RLock:
    """Serialize same-process coordinator instances before the file lock.

    The file lock remains the cross-process authority.  This process-local
    layer closes a Windows ABA window where one coordinator can create the
    same lock pathname after another closes its handle but before that first
    coordinator unlinks the pathname.
    """

    key = os.path.normcase(str(path.expanduser().resolve()))
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


class CommitCoordinatorError(RuntimeError):
    """Base error raised by the central generated-asset commit coordinator."""


class CommitValidationError(CommitCoordinatorError, ValueError):
    """A commit plan or durable journal does not satisfy the contract."""


class CommitConflictError(CommitCoordinatorError):
    """An idempotency key, immutable object, or CAS base conflicts."""


class CommitCasConflictError(CommitConflictError):
    """A named mutable target no longer has the committed expected digest."""

    def __init__(self, target_path: str, expected_hash: str, actual_hash: str) -> None:
        self.target_path = target_path
        self.expected_hash = expected_hash
        self.actual_hash = actual_hash
        super().__init__(
            f"CAS conflict for {target_path}: expected "
            f"{expected_hash or '<missing>'}, got {actual_hash or '<missing>'}"
        )


class CommitNotPreparedError(CommitCoordinatorError):
    """The requested commit has no durable prepared journal."""


class CommitRecoveryError(CommitCoordinatorError):
    """A prepared transaction cannot be continued or safely discarded."""


class InjectedCommitFault(CommitCoordinatorError):
    """Convenience exception for coordinator fault-injection tests."""


FaultInjector = Callable[[str, Mapping[str, Any]], None]


@dataclass(frozen=True, slots=True)
class CommitObject:
    """One staged object materialized by a generated-asset commit.

    ``target_path`` is always relative to the central team root.  ``immutable``
    means that an existing target is accepted only when it has exactly the same
    digest.  Mutable control objects can additionally use
    ``expected_content_hash`` as a compare-and-swap guard.  An empty expected
    hash explicitly means that the target must not yet be committed.

    ``content`` can be absent only in a descriptor read from a journal.  A new
    plan needs either content or a matching object that is already staged.
    """

    target_path: str
    content: bytes | str | None = field(default=None, repr=False)
    role: str = "control"
    immutable: bool = False
    expected_content_hash: str | None = None
    content_hash: str = ""
    size: int = -1

    def __post_init__(self) -> None:
        normalized_path = normalize_target_path(self.target_path)
        object.__setattr__(self, "target_path", normalized_path)

        role = str(self.role).strip()
        if not _ROLE_PATTERN.fullmatch(role):
            raise CommitValidationError(f"invalid commit object role: {self.role!r}")
        object.__setattr__(self, "role", role)

        content = self.content
        if isinstance(content, str):
            content = content.encode("utf-8")
            object.__setattr__(self, "content", content)
        elif content is not None and not isinstance(content, bytes):
            raise CommitValidationError("commit object content must be bytes, text, or None")

        if self.expected_content_hash is not None:
            _validate_expected_hash(self.expected_content_hash)

        if content is not None:
            digest = sha256_bytes(content)
            if self.content_hash and self.content_hash != digest:
                raise CommitValidationError(
                    f"content hash mismatch for {normalized_path}: "
                    f"expected {self.content_hash}, got {digest}"
                )
            if self.size not in {-1, len(content)}:
                raise CommitValidationError(
                    f"content size mismatch for {normalized_path}: "
                    f"expected {self.size}, got {len(content)}"
                )
            object.__setattr__(self, "content_hash", digest)
            object.__setattr__(self, "size", len(content))
            return

        _validate_digest(self.content_hash, field_name="content_hash")
        if self.size < 0:
            raise CommitValidationError("descriptor-only commit objects require a non-negative size")

    @classmethod
    def from_text(
        cls,
        target_path: str,
        content: str,
        *,
        role: str = "control",
        immutable: bool = False,
        expected_content_hash: str | None = None,
    ) -> CommitObject:
        return cls(
            target_path=target_path,
            content=content,
            role=role,
            immutable=immutable,
            expected_content_hash=expected_content_hash,
        )

    @classmethod
    def from_json(
        cls,
        target_path: str,
        value: Any,
        *,
        role: str = "control",
        immutable: bool = False,
        expected_content_hash: str | None = None,
    ) -> CommitObject:
        content = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        return cls(
            target_path=target_path,
            content=content,
            role=role,
            immutable=immutable,
            expected_content_hash=expected_content_hash,
        )

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> CommitObject:
        encoded = value.get("content_base64")
        content: bytes | None = None
        if encoded is not None:
            if not isinstance(encoded, str):
                raise CommitValidationError("content_base64 must be a string")
            try:
                content = base64.b64decode(encoded.encode("ascii"), validate=True)
            except (UnicodeEncodeError, ValueError) as exc:
                raise CommitValidationError("content_base64 is not valid base64") from exc
        immutable = value.get("immutable", False)
        if not isinstance(immutable, bool):
            raise CommitValidationError("immutable must be a boolean")
        return cls(
            target_path=str(value.get("target_path", "")),
            content=content,
            role=str(value.get("role", "control")),
            immutable=immutable,
            expected_content_hash=_optional_string(value.get("expected_content_hash")),
            content_hash=str(value.get("content_hash", "")),
            size=_strict_int(value.get("size", -1), field_name="size"),
        )

    def to_dict(self, *, include_content: bool = True) -> dict[str, Any]:
        value: dict[str, Any] = {
            "target_path": self.target_path,
            "role": self.role,
            "immutable": self.immutable,
            "expected_content_hash": self.expected_content_hash,
            "content_hash": self.content_hash,
            "size": self.size,
        }
        if include_content and self.content is not None:
            value["content_base64"] = base64.b64encode(self.content).decode("ascii")
        return value


@dataclass(frozen=True, slots=True)
class CommitPlan:
    """Complete deterministic input to one central generated-asset commit."""

    commit_id: str
    proposal_id: str
    proposal_payload_hash: str
    objects: tuple[CommitObject, ...] | Sequence[CommitObject]
    receipt_payload: dict[str, Any] | Mapping[str, Any]
    canonical_base: dict[str, Any] | Mapping[str, Any] = field(default_factory=dict)
    head_update: dict[str, Any] | Mapping[str, Any] = field(default_factory=dict)
    manifest_update: dict[str, Any] | Mapping[str, Any] = field(default_factory=dict)
    search_generation: dict[str, Any] | Mapping[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] | Mapping[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=now_iso)

    def __post_init__(self) -> None:
        _validate_id(self.commit_id, field_name="commit_id")
        _validate_id(self.proposal_id, field_name="proposal_id")
        _validate_digest(self.proposal_payload_hash, field_name="proposal_payload_hash")

        objects = tuple(self.objects)
        if any(not isinstance(item, CommitObject) for item in objects):
            raise CommitValidationError("objects must contain only CommitObject values")
        target_paths = [item.target_path for item in objects]
        if len(set(target_paths)) != len(target_paths):
            raise CommitValidationError("a commit plan cannot contain duplicate target paths")
        object.__setattr__(self, "objects", objects)

        for field_name in (
            "receipt_payload",
            "canonical_base",
            "head_update",
            "manifest_update",
            "search_generation",
            "metadata",
        ):
            raw = getattr(self, field_name)
            if not isinstance(raw, Mapping):
                raise CommitValidationError(f"{field_name} must be a JSON object")
            object.__setattr__(self, field_name, _json_clone(dict(raw)))

        if not isinstance(self.created_at, str) or not self.created_at.strip():
            raise CommitValidationError("created_at must be a non-empty string")

        self._validate_search_generation()

    @property
    def plan_hash(self) -> str:
        return sha256_bytes(_canonical_json_bytes(self.hash_material()))

    def hash_material(self) -> dict[str, Any]:
        return {
            "commit_id": self.commit_id,
            "proposal_id": self.proposal_id,
            "proposal_payload_hash": self.proposal_payload_hash,
            "objects": [item.to_dict(include_content=False) for item in self.objects],
            "receipt_payload": self.receipt_payload,
            "canonical_base": self.canonical_base,
            "head_update": self.head_update,
            "manifest_update": self.manifest_update,
            "search_generation": self.search_generation,
            "metadata": self.metadata,
        }

    def to_dict(self, *, include_content: bool = True) -> dict[str, Any]:
        return {
            **self.hash_material(),
            "objects": [item.to_dict(include_content=include_content) for item in self.objects],
            "created_at": self.created_at,
            "plan_hash": self.plan_hash,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> CommitPlan:
        raw_objects = value.get("objects", [])
        if not isinstance(raw_objects, list):
            raise CommitValidationError("objects must be a JSON array")
        plan = cls(
            commit_id=str(value.get("commit_id", "")),
            proposal_id=str(value.get("proposal_id", "")),
            proposal_payload_hash=str(value.get("proposal_payload_hash", "")),
            objects=tuple(CommitObject.from_dict(item) for item in raw_objects if isinstance(item, Mapping)),
            receipt_payload=_mapping(value.get("receipt_payload"), field_name="receipt_payload"),
            canonical_base=_mapping(value.get("canonical_base", {}), field_name="canonical_base"),
            head_update=_mapping(value.get("head_update", {}), field_name="head_update"),
            manifest_update=_mapping(value.get("manifest_update", {}), field_name="manifest_update"),
            search_generation=_mapping(value.get("search_generation", {}), field_name="search_generation"),
            metadata=_mapping(value.get("metadata", {}), field_name="metadata"),
            created_at=str(value.get("created_at", "")),
        )
        if len(plan.objects) != len(raw_objects):
            raise CommitValidationError("each objects entry must be a JSON object")
        stated_hash = str(value.get("plan_hash", ""))
        if stated_hash and stated_hash != plan.plan_hash:
            raise CommitValidationError(
                f"plan hash mismatch: expected {stated_hash}, calculated {plan.plan_hash}"
            )
        return plan

    def _validate_search_generation(self) -> None:
        if not self.search_generation:
            return
        required = {"base_generation_id", "generation_id", "digest"}
        missing = sorted(required - set(self.search_generation))
        if missing:
            raise CommitValidationError(
                "search_generation is missing required fields: " + ", ".join(missing)
            )
        generation_id = self.search_generation.get("generation_id")
        base_generation_id = self.search_generation.get("base_generation_id")
        if not isinstance(generation_id, str) or not generation_id:
            raise CommitValidationError("search_generation.generation_id must be non-empty")
        if not isinstance(base_generation_id, str):
            raise CommitValidationError("search_generation.base_generation_id must be a string")
        stated_digest = str(self.search_generation.get("digest", ""))
        _validate_digest(stated_digest, field_name="search_generation.digest")
        if not any(item.role == "search_generation" for item in self.objects):
            raise CommitValidationError(
                "search_generation requires at least one complete generation object"
            )
        calculated = compute_generation_digest(self.objects)
        if stated_digest != calculated:
            raise CommitValidationError(
                f"search generation digest mismatch: expected {stated_digest}, calculated {calculated}"
            )


def compute_generation_digest(objects: Sequence[CommitObject]) -> str:
    """Digest the complete set of objects whose role is ``search_generation``."""

    entries = sorted(
        (
            {
                "target_path": item.target_path,
                "content_hash": item.content_hash,
                "size": item.size,
            }
            for item in objects
            if item.role == "search_generation"
        ),
        key=lambda item: item["target_path"],
    )
    return sha256_bytes(_canonical_json_bytes(entries))


class CentralCommitCoordinator:
    """Durable coordinator for generated-route multi-object commits.

    Staged files and per-step materialization are recoverable but do not define
    visibility.  The visibility boundary is the single SQLite WAL transaction
    that inserts the commit marker, object map, terminal Proposal receipt, and
    active target pointers.  Readers must resolve files with
    :meth:`resolve_committed_target` (or otherwise verify the committed control
    record) instead of trusting the presence of a materialized file.

    Construction recovers prepared journals before returning by default, so a
    caller can open Proposal ingress only after it has a coordinator instance.
    """

    def __init__(
        self,
        team_root: str | Path,
        *,
        fault_injector: FaultInjector | Callable[..., None] | None = None,
        lock_timeout: float = 15.0,
        recover_on_startup: bool = True,
    ) -> None:
        self.team_root = Path(team_root).expanduser().resolve()
        self.transaction_root = self.team_root / "transactions" / "generated-commits"
        self.staging_root = self.transaction_root / "staging"
        self.committed_object_root = self.transaction_root / "objects"
        self.control_db_path = self.transaction_root / "control.sqlite3"
        self.lock_path = self.transaction_root / ".coordinator.lock"
        self.fault_injector = fault_injector
        self.lock_timeout = lock_timeout
        self._thread_lock = _process_lock_for(self.lock_path)

        self.transaction_root.mkdir(parents=True, exist_ok=True)
        self._initialize_control_db()
        self.startup_recovery_results: list[dict[str, Any]] = []
        if recover_on_startup:
            self.startup_recovery_results = self.recover()

    def prepare(self, plan: CommitPlan | Mapping[str, Any]) -> dict[str, Any]:
        normalized_plan = plan if isinstance(plan, CommitPlan) else CommitPlan.from_dict(plan)
        with self._coordinator_lock():
            return self._prepare_locked(normalized_plan)

    def commit(self, commit_id: str) -> dict[str, Any]:
        _validate_id(commit_id, field_name="commit_id")
        with self._coordinator_lock():
            return self._commit_locked(commit_id)

    def execute(self, plan: CommitPlan | Mapping[str, Any]) -> dict[str, Any]:
        normalized_plan = plan if isinstance(plan, CommitPlan) else CommitPlan.from_dict(plan)
        with self._coordinator_lock():
            journal = self._prepare_locked(normalized_plan)
            if journal.get("state") == "committed":
                return journal
            return self._commit_locked(normalized_plan.commit_id)

    def recover(self) -> list[dict[str, Any]]:
        """Recover every journal and discard staging that has no journal."""

        results: list[dict[str, Any]] = []
        with self._coordinator_lock():
            journal_paths = sorted(self.transaction_root.glob("*.json"), key=lambda item: item.name)
            known_commit_ids: set[str] = set()
            for journal_path in journal_paths:
                journal = self._read_journal_path(journal_path)
                commit_id = str(journal.get("commit_id", ""))
                _validate_id(commit_id, field_name="journal.commit_id")
                if journal_path != self.journal_path(commit_id):
                    raise CommitRecoveryError(f"journal filename does not match commit id: {journal_path}")
                known_commit_ids.add(commit_id)

                state = str(journal.get("state", ""))
                if state == "prepared":
                    control_record = self._read_commit_record(commit_id)
                    if control_record is not None:
                        completed = self._finalize_from_control_record(journal, control_record)
                        results.append(_recovery_result(completed, "replayed_committed_receipt"))
                        continue
                    proposal_receipt = self.read_terminal_receipt(str(journal["proposal_id"]))
                    if proposal_receipt is not None:
                        if (
                            proposal_receipt["proposal_payload_hash"]
                            != journal["proposal_payload_hash"]
                        ):
                            raise CommitConflictError(
                                f"proposal {journal['proposal_id']} recovered with a different payload hash"
                            )
                        completed = self._finalize_deduplicated_journal(
                            journal,
                            proposal_receipt,
                        )
                        results.append(_recovery_result(completed, "replayed_committed_receipt"))
                        continue
                    try:
                        self._validate_staging(journal)
                    except CommitValidationError as exc:
                        discarded = self._discard_prepared_locked(journal, reason=str(exc))
                        results.append(_recovery_result(discarded, "discarded_invalid_staging"))
                        continue
                    try:
                        completed = self._commit_locked(
                            commit_id,
                            recovery_decision="continue_commit",
                        )
                    except CommitConflictError as exc:
                        discarded = self.read_journal(commit_id)
                        if discarded is None or discarded.get("state") != "discarded":
                            raise CommitRecoveryError(
                                f"recovery conflict for {commit_id} was not durably discarded"
                            ) from exc
                        result = _recovery_result(discarded, "discarded_commit_conflict")
                        result["conflict"] = str(exc)
                        results.append(result)
                        continue
                    results.append(_recovery_result(completed, "continued_commit"))
                    continue

                if state == "committed":
                    deduplicated_from = str(journal.get("deduplicated_from_commit_id", ""))
                    control_record = self._read_commit_record(deduplicated_from or commit_id)
                    if control_record is None:
                        raise CommitRecoveryError(
                            f"journal {commit_id} says committed but has no committed control record"
                        )
                    if deduplicated_from:
                        completed = self._verify_deduplicated_journal(journal, control_record)
                    else:
                        completed = self._finalize_from_control_record(journal, control_record)
                    results.append(_recovery_result(completed, "cleaned_committed"))
                    continue

                if state == "discarded":
                    self._release_prepared_reservation(journal)
                    self._remove_staging(commit_id)
                    results.append(_recovery_result(journal, "confirmed_discarded"))
                    continue

                raise CommitRecoveryError(f"journal {commit_id} has unknown state {state!r}")

            staging_candidates = (
                self.staging_root.iterdir()
                if self.staging_root.is_dir()
                else ()
            )
            for candidate in sorted(staging_candidates, key=lambda item: item.name):
                if not candidate.is_dir() or candidate.name in known_commit_ids:
                    continue
                _validate_id(candidate.name, field_name="orphan staging commit_id")
                self._remove_tree(candidate)
                results.append(
                    {
                        "commit_id": candidate.name,
                        "state": "discarded",
                        "recovery_action": "discarded_orphan_staging",
                        "receipt_payload": {},
                    }
                )
            committed_candidates = (
                self.committed_object_root.iterdir()
                if self.committed_object_root.is_dir()
                else ()
            )
            for candidate in sorted(
                committed_candidates,
                key=lambda item: item.name,
            ):
                if not candidate.is_dir():
                    continue
                _validate_id(candidate.name, field_name="orphan object commit_id")
                if self._read_commit_record(candidate.name) is not None:
                    continue
                journal = self.read_journal(candidate.name)
                if journal is not None and journal.get("state") == "prepared":
                    continue
                self._remove_tree(candidate)
                results.append(
                    {
                        "commit_id": candidate.name,
                        "state": "discarded",
                        "recovery_action": "discarded_orphan_committed_objects",
                        "receipt_payload": {},
                    }
                )
        return results

    def journal_path(self, commit_id: str) -> Path:
        _validate_id(commit_id, field_name="commit_id")
        return self.transaction_root / f"{commit_id}.json"

    def read_journal(self, commit_id: str) -> dict[str, Any] | None:
        path = self.journal_path(commit_id)
        if not path.exists():
            return None
        return self._read_journal_path(path)

    def read_commit_record(self, commit_id: str) -> dict[str, Any] | None:
        _validate_id(commit_id, field_name="commit_id")
        return self._read_commit_record(commit_id)

    def read_terminal_receipt(
        self,
        proposal_id: str,
        *,
        proposal_payload_hash: str | None = None,
    ) -> dict[str, Any] | None:
        _validate_id(proposal_id, field_name="proposal_id")
        if proposal_payload_hash is not None:
            _validate_digest(proposal_payload_hash, field_name="proposal_payload_hash")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT proposal_payload_hash, commit_id, receipt_json, committed_at "
                "FROM proposal_receipts WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
        if row is None:
            return None
        if proposal_payload_hash is not None and row["proposal_payload_hash"] != proposal_payload_hash:
            raise CommitConflictError(
                f"proposal {proposal_id} already has a terminal receipt for a different payload hash"
            )
        return {
            "proposal_id": proposal_id,
            "proposal_payload_hash": row["proposal_payload_hash"],
            "commit_id": row["commit_id"],
            "receipt_payload": json.loads(row["receipt_json"]),
            "committed_at": row["committed_at"],
        }

    def resolve_committed_target(
        self,
        target_path: str,
        *,
        commit_id: str | None = None,
        verify_digest: bool = True,
    ) -> Path:
        normalized = normalize_target_path(target_path)
        if commit_id is not None:
            _validate_id(commit_id, field_name="commit_id")
            query = (
                "SELECT content_hash, object_path, immutable FROM committed_objects "
                "WHERE commit_id = ? AND target_path = ?"
            )
            parameters: tuple[Any, ...] = (commit_id, normalized)
        else:
            query = (
                "SELECT objects.content_hash, objects.object_path, objects.immutable "
                "FROM active_targets AS active "
                "JOIN committed_objects AS objects "
                "ON objects.commit_id = active.commit_id "
                "AND objects.target_path = active.target_path "
                "WHERE active.target_path = ?"
            )
            parameters = (normalized,)
        with self._connect() as connection:
            row = connection.execute(query, parameters).fetchone()
        if row is None:
            raise FileNotFoundError(f"target is not visible through a committed control record: {normalized}")
        if row["immutable"]:
            target = self._target_path(str(row["object_path"]))
            if target != self._target_path(normalized):
                raise CommitRecoveryError(
                    f"immutable committed object path differs from its canonical target: {normalized}"
                )
        else:
            target = self._internal_path(str(row["object_path"]))
            if not target.is_relative_to(self.committed_object_root.resolve()):
                raise CommitRecoveryError(
                    f"committed object path escaped its object store: {normalized}"
                )
        if not target.is_file():
            raise CommitRecoveryError(f"committed object is missing: {normalized}")
        if verify_digest:
            actual = sha256_file(target)
            if actual != row["content_hash"]:
                raise CommitRecoveryError(
                    f"committed target digest mismatch for {normalized}: "
                    f"expected {row['content_hash']}, got {actual}"
                )
        return target

    def read_committed_bytes(
        self,
        target_path: str,
        *,
        commit_id: str | None = None,
    ) -> bytes:
        return self.resolve_committed_target(target_path, commit_id=commit_id).read_bytes()

    def prune_derived_immutable_targets(
        self,
        *,
        target_prefix: str,
        retained_prefixes: Sequence[str],
        role: str,
        guard_target_path: str = "",
        expected_guard_content_hash: str = "",
    ) -> dict[str, Any]:
        """Remove unreachable immutable derived targets under one namespace.

        Canonical revision bodies and control objects are intentionally outside
        this API.  Callers must provide the exact derived-object role and the
        retained generation prefixes.  A Windows file still held by a reader
        is left registered and retried by a later prune pass.
        """

        normalized_prefix = _normalize_target_prefix(target_prefix)
        normalized_retained = tuple(
            sorted(
                {
                    _normalize_target_prefix(value)
                    for value in retained_prefixes
                }
            )
        )
        if not role or any(
            not value.startswith(normalized_prefix)
            for value in normalized_retained
        ):
            raise CommitValidationError(
                "derived target retention prefix is outside its namespace"
            )
        normalized_guard = (
            normalize_target_path(guard_target_path)
            if guard_target_path
            else ""
        )
        if bool(normalized_guard) != bool(expected_guard_content_hash):
            raise CommitValidationError(
                "derived target pruning guard is incomplete"
            )
        if expected_guard_content_hash:
            _validate_digest(
                expected_guard_content_hash,
                field_name="expected_guard_content_hash",
            )

        removed: list[str] = []
        deferred: list[str] = []
        with self._coordinator_lock():
            with self._connect() as connection:
                if normalized_guard:
                    guard = connection.execute(
                        "SELECT content_hash FROM active_targets "
                        "WHERE target_path=?",
                        (normalized_guard,),
                    ).fetchone()
                    actual_guard_hash = (
                        str(guard["content_hash"])
                        if guard is not None
                        else MISSING_CONTENT_HASH
                    )
                    if actual_guard_hash != expected_guard_content_hash:
                        return {
                            "removed_target_count": 0,
                            "deferred_target_count": 0,
                            "removed_targets": [],
                            "deferred_targets": [],
                            "skipped": True,
                            "reason": "derived_retention_guard_changed",
                        }
                rows = connection.execute(
                    "SELECT active.target_path, active.commit_id, "
                    "objects.immutable, objects.role "
                    "FROM active_targets active "
                    "JOIN committed_objects objects "
                    "ON objects.commit_id=active.commit_id "
                    "AND objects.target_path=active.target_path "
                    "WHERE active.target_path LIKE ? AND objects.role=? "
                    "ORDER BY active.target_path",
                    (normalized_prefix + "%", role),
                ).fetchall()
                for row in rows:
                    target_path = str(row["target_path"])
                    if any(
                        target_path.startswith(prefix)
                        for prefix in normalized_retained
                    ):
                        continue
                    if not bool(row["immutable"]):
                        raise CommitValidationError(
                            "derived target pruning encountered a mutable object"
                        )
                    target = self._target_path(target_path)
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        deferred.append(target_path)
                        continue
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        connection.execute(
                            "DELETE FROM active_targets "
                            "WHERE target_path=? AND commit_id=?",
                            (target_path, str(row["commit_id"])),
                        )
                        connection.execute(
                            "DELETE FROM committed_objects "
                            "WHERE target_path=? AND commit_id=?",
                            (target_path, str(row["commit_id"])),
                        )
                        connection.commit()
                    except BaseException:
                        if connection.in_transaction:
                            connection.rollback()
                        raise
                    removed.append(target_path)

        root = self._target_path(normalized_prefix + ".retention-root")
        root = root.parent
        if root.is_dir():
            directories = sorted(
                (path for path in root.rglob("*") if path.is_dir()),
                key=lambda path: len(path.parts),
                reverse=True,
            )
            for directory in directories:
                try:
                    directory.rmdir()
                except OSError:
                    continue
        return {
            "removed_target_count": len(removed),
            "deferred_target_count": len(deferred),
            "removed_targets": removed,
            "deferred_targets": deferred,
            "skipped": False,
            "reason": "",
        }

    def _prepare_locked(self, plan: CommitPlan) -> dict[str, Any]:
        control_record = self._read_commit_record(plan.commit_id)
        if control_record is not None:
            self._assert_same_plan(control_record, plan)
            return self._ensure_committed_journal_from_plan(plan, control_record)

        proposal_receipt = self.read_terminal_receipt(plan.proposal_id)
        if proposal_receipt is not None:
            if proposal_receipt["proposal_payload_hash"] != plan.proposal_payload_hash:
                raise CommitConflictError(
                    f"proposal {plan.proposal_id} was already committed with a different payload hash"
                )
            return self._write_deduplicated_journal(plan, proposal_receipt)

        reservation = self._read_prepared_reservation(plan.proposal_id)
        if reservation is not None:
            if reservation["proposal_payload_hash"] != plan.proposal_payload_hash:
                raise CommitConflictError(
                    f"proposal {plan.proposal_id} is prepared with a different payload hash"
                )
            if reservation["commit_id"] != plan.commit_id:
                raise CommitConflictError(
                    f"proposal {plan.proposal_id} is already prepared by commit "
                    f"{reservation['commit_id']}"
                )
            if reservation["plan_hash"] != plan.plan_hash:
                raise CommitConflictError(
                    f"commit id {plan.commit_id} is reserved for a different plan hash"
                )

        path = self.journal_path(plan.commit_id)
        existing = self._read_journal_path(path) if path.exists() else None
        if existing is not None:
            if existing.get("plan_hash") != plan.plan_hash:
                raise CommitConflictError(
                    f"commit id {plan.commit_id} already belongs to a different plan hash"
                )
            state = str(existing.get("state", ""))
            if state == "committed":
                return existing
            if state == "prepared":
                self._restage_missing_objects(plan, existing)
                self._validate_staging(existing)
                self._reserve_prepared(existing)
                return existing
            if state != "discarded":
                raise CommitValidationError(f"commit journal has unknown state {state!r}")

        self._inject("before_stage", commit_id=plan.commit_id, plan_hash=plan.plan_hash)
        self._remove_staging(plan.commit_id)
        staged_objects = self._stage_plan(plan)
        journal = {
            "schema_version": JOURNAL_SCHEMA_VERSION,
            "commit_id": plan.commit_id,
            "plan_hash": plan.plan_hash,
            "proposal_id": plan.proposal_id,
            "proposal_payload_hash": plan.proposal_payload_hash,
            "state": "prepared",
            "recovery_decision": "continue_commit",
            "plan": plan.to_dict(include_content=False),
            "staged_objects": staged_objects,
            "before_images": [],
            "applied_steps": [],
            "rollback_steps": [],
            "receipt_payload": plan.receipt_payload,
            "prepared_at": now_iso(),
            "committed_at": "",
            "cleanup_completed_at": "",
        }
        self._inject("before_prepared", commit_id=plan.commit_id, plan_hash=plan.plan_hash)
        self._write_journal(journal)
        self._reserve_prepared(journal)
        self._inject("after_prepared", commit_id=plan.commit_id, plan_hash=plan.plan_hash)
        return journal

    def _commit_locked(
        self,
        commit_id: str,
        *,
        recovery_decision: str = "normal_commit",
    ) -> dict[str, Any]:
        journal_path = self.journal_path(commit_id)
        if not journal_path.exists():
            raise CommitNotPreparedError(f"commit {commit_id} has no prepared journal")
        journal = self._read_journal_path(journal_path)

        control_record = self._read_commit_record(commit_id)
        if control_record is not None:
            self._assert_same_journal(control_record, journal)
            return self._finalize_from_control_record(journal, control_record)

        deduplicated_from = str(journal.get("deduplicated_from_commit_id", ""))
        if journal.get("state") == "committed" and deduplicated_from:
            source_record = self._read_commit_record(deduplicated_from)
            if source_record is None:
                raise CommitRecoveryError(
                    f"deduplicated journal {commit_id} references missing commit {deduplicated_from}"
                )
            return self._verify_deduplicated_journal(journal, source_record)

        if journal.get("state") == "committed":
            raise CommitRecoveryError(
                f"journal {commit_id} says committed but has no committed control record"
            )
        if journal.get("state") != "prepared":
            raise CommitNotPreparedError(f"commit {commit_id} is {journal.get('state')!r}, not prepared")

        self._reserve_prepared(journal)
        proposal_receipt = self.read_terminal_receipt(str(journal["proposal_id"]))
        if proposal_receipt is not None:
            if proposal_receipt["proposal_payload_hash"] != journal["proposal_payload_hash"]:
                raise CommitConflictError(
                    f"proposal {journal['proposal_id']} was already committed with a different payload hash"
                )
            return self._finalize_deduplicated_journal(journal, proposal_receipt)

        journal["recovery_decision"] = recovery_decision
        self._validate_staging(journal)
        try:
            self._validate_control_preconditions(journal)
            self._preflight_targets(journal)
        except CommitConflictError as exc:
            # A deterministic base/CAS conflict is not a crash to retry at
            # every startup.  No replace has happened yet, so persist the
            # discard decision and let the domain layer rebase or branch.
            self._discard_prepared_locked(journal, reason=str(exc))
            raise
        journal = self._stage_committed_objects(journal)
        journal = self._capture_before_images(journal)

        applied_indexes = {
            _strict_int(item.get("index"), field_name="applied_steps.index")
            for item in journal.get("applied_steps", [])
            if isinstance(item, Mapping)
        }
        for staged in journal["staged_objects"]:
            index = _strict_int(staged.get("index"), field_name="staged_objects.index")
            if index in applied_indexes:
                self._verify_materialized_step(staged)
                continue
            target = self._target_path(str(staged["target_path"]))
            desired_hash = str(staged["content_hash"])
            if target.is_file() and sha256_file(target) == desired_hash:
                journal = self._checkpoint_applied(journal, staged)
                continue

            self._verify_step_precondition_again(journal, staged)
            self._inject(
                "before_step_replace",
                commit_id=commit_id,
                index=index,
                target_path=staged["target_path"],
            )
            staged_path = self._internal_path(str(staged["staged_path"]))
            self._atomic_copy_file(staged_path, target)
            self._inject(
                "after_step_replace",
                commit_id=commit_id,
                index=index,
                target_path=staged["target_path"],
            )
            journal = self._checkpoint_applied(journal, staged)

        self._inject("before_control_commit", commit_id=commit_id, plan_hash=journal["plan_hash"])
        control_record = self._record_control_commit(journal)
        self._inject("after_control_commit", commit_id=commit_id, plan_hash=journal["plan_hash"])
        return self._finalize_from_control_record(journal, control_record)

    def _stage_plan(self, plan: CommitPlan) -> list[dict[str, Any]]:
        commit_staging = self.staging_root / plan.commit_id / "objects"
        commit_staging.mkdir(parents=True, exist_ok=True)
        staged_objects: list[dict[str, Any]] = []
        for index, item in enumerate(plan.objects):
            if item.content is None:
                raise CommitValidationError(
                    f"new plan object has no content to stage: {item.target_path}"
                )
            filename = f"{index:04d}-{item.content_hash.removeprefix('sha256:')}.blob"
            staged_path = commit_staging / filename
            self._atomic_write_bytes(staged_path, item.content, replace=False)
            relative_staged = staged_path.relative_to(self.team_root).as_posix()
            staged_objects.append(
                {
                    "index": index,
                    **item.to_dict(include_content=False),
                    "staged_path": relative_staged,
                }
            )
            self._inject(
                "after_object_staged",
                commit_id=plan.commit_id,
                index=index,
                target_path=item.target_path,
                content_hash=item.content_hash,
            )
        return staged_objects

    def _restage_missing_objects(
        self,
        plan: CommitPlan,
        journal: Mapping[str, Any],
    ) -> None:
        staged_entries = journal.get("staged_objects", [])
        if not isinstance(staged_entries, list) or len(staged_entries) != len(plan.objects):
            raise CommitValidationError("prepared journal object list does not match the plan")
        for item, staged in zip(plan.objects, staged_entries, strict=True):
            staged_path = self._internal_path(str(staged.get("staged_path", "")))
            if staged_path.is_file() and sha256_file(staged_path) == item.content_hash:
                continue
            if item.content is None:
                raise CommitValidationError(f"staged object is missing: {item.target_path}")
            self._atomic_write_bytes(staged_path, item.content)

    def _validate_staging(self, journal: Mapping[str, Any]) -> None:
        self._validate_journal_shape(journal)
        staged_objects = journal.get("staged_objects")
        if not isinstance(staged_objects, list):
            raise CommitValidationError("journal staged_objects must be an array")
        plan = CommitPlan.from_dict(_mapping(journal.get("plan"), field_name="journal.plan"))
        if len(staged_objects) != len(plan.objects):
            raise CommitValidationError("journal staged object count does not match its plan")
        for index, (staged, planned) in enumerate(zip(staged_objects, plan.objects, strict=True)):
            if not isinstance(staged, Mapping):
                raise CommitValidationError("each staged object must be a JSON object")
            if _strict_int(staged.get("index"), field_name="staged_objects.index") != index:
                raise CommitValidationError("staged object indexes must be contiguous and ordered")
            descriptor = CommitObject.from_dict(staged)
            if descriptor.to_dict(include_content=False) != planned.to_dict(include_content=False):
                raise CommitValidationError("staged object descriptor does not match the commit plan")
            staged_path = self._internal_path(str(staged.get("staged_path", "")))
            expected_parent = (self.staging_root / str(journal["commit_id"])).resolve()
            if not staged_path.is_relative_to(expected_parent):
                raise CommitValidationError("staged object path escapes its commit staging directory")
            if not staged_path.is_file():
                raise CommitValidationError(f"staged object is missing: {descriptor.target_path}")
            if staged_path.stat().st_size != descriptor.size:
                raise CommitValidationError(f"staged object size changed: {descriptor.target_path}")
            actual_hash = sha256_file(staged_path)
            if actual_hash != descriptor.content_hash:
                raise CommitValidationError(f"staged object digest changed: {descriptor.target_path}")

    def _capture_before_images(self, journal: dict[str, Any]) -> dict[str, Any]:
        existing = journal.get("before_images", [])
        if existing:
            if not isinstance(existing, list) or len(existing) != len(journal["staged_objects"]):
                raise CommitValidationError("journal before_images is incomplete")
            return journal

        backup_root = self.staging_root / str(journal["commit_id"]) / "before"
        backup_root.mkdir(parents=True, exist_ok=True)
        before_images: list[dict[str, Any]] = []
        for staged in journal["staged_objects"]:
            index = _strict_int(staged["index"], field_name="staged_objects.index")
            target = self._target_path(str(staged["target_path"]))
            if not target.is_file():
                before_images.append(
                    {
                        "index": index,
                        "target_path": staged["target_path"],
                        "existed": False,
                        "content_hash": "",
                        "size": 0,
                        "staged_path": "",
                    }
                )
                continue
            content = target.read_bytes()
            digest = sha256_bytes(content)
            backup_path = backup_root / f"{index:04d}-{digest.removeprefix('sha256:')}.blob"
            self._atomic_write_bytes(backup_path, content, replace=False)
            before_images.append(
                {
                    "index": index,
                    "target_path": staged["target_path"],
                    "existed": True,
                    "content_hash": digest,
                    "size": len(content),
                    "staged_path": backup_path.relative_to(self.team_root).as_posix(),
                }
            )
        journal["before_images"] = before_images
        self._write_journal(journal)
        self._inject("after_before_images", commit_id=journal["commit_id"])
        return journal

    def _stage_committed_objects(self, journal: dict[str, Any]) -> dict[str, Any]:
        """Create durable content-addressed objects before the control commit.

        Immutable objects use their canonical content-addressed target and are
        never duplicated.  Mutable control objects get a versioned control
        snapshot so readers retain the old committed view while convenience
        paths are being replaced.  In both cases the WAL control record is the
        only path by which a reader can resolve the new bytes.
        """

        changed = False
        for staged in journal["staged_objects"]:
            index = _strict_int(staged["index"], field_name="staged_objects.index")
            if staged.get("immutable") is True:
                object_path = self._target_path(str(staged["target_path"]))
            else:
                object_path = self._committed_object_path(
                    str(journal["commit_id"]),
                    index,
                    str(staged["content_hash"]),
                )
                staged_path = self._internal_path(str(staged["staged_path"]))
                self._atomic_copy_file(staged_path, object_path, replace=False)
            relative = object_path.relative_to(self.team_root).as_posix()
            if staged.get("committed_object_path") != relative:
                staged["committed_object_path"] = relative
                changed = True
        if changed or not journal.get("committed_objects_ready_at"):
            journal["committed_objects_ready_at"] = now_iso()
            self._write_journal(journal)
        return journal

    def _checkpoint_applied(
        self,
        journal: dict[str, Any],
        staged: Mapping[str, Any],
    ) -> dict[str, Any]:
        index = _strict_int(staged.get("index"), field_name="staged_objects.index")
        if not any(
            isinstance(item, Mapping) and item.get("index") == index
            for item in journal["applied_steps"]
        ):
            journal["applied_steps"].append(
                {
                    "index": index,
                    "target_path": staged["target_path"],
                    "content_hash": staged["content_hash"],
                    "applied_at": now_iso(),
                }
            )
            self._write_journal(journal)
        self._inject(
            "after_step_checkpoint",
            commit_id=journal["commit_id"],
            index=index,
            target_path=staged["target_path"],
        )
        return journal

    def _preflight_targets(self, journal: Mapping[str, Any]) -> None:
        applied_indexes = {
            item.get("index")
            for item in journal.get("applied_steps", [])
            if isinstance(item, Mapping)
        }
        for staged in journal["staged_objects"]:
            index = staged["index"]
            target = self._target_path(str(staged["target_path"]))
            if target.exists() and not target.is_file():
                raise CommitConflictError(
                    f"commit target exists but is not a file: {staged['target_path']}"
                )
            current_hash = sha256_file(target) if target.is_file() else MISSING_CONTENT_HASH
            desired_hash = str(staged["content_hash"])
            if index in applied_indexes:
                if current_hash != desired_hash:
                    raise CommitRecoveryError(
                        f"applied target changed before control commit: {staged['target_path']}"
                    )
                continue
            if current_hash == desired_hash:
                continue
            if staged.get("immutable") is True and current_hash:
                raise CommitConflictError(
                    f"immutable target already exists with different content: {staged['target_path']}"
                )
            expected_hash = staged.get("expected_content_hash")
            if expected_hash is not None and current_hash != expected_hash:
                raise CommitCasConflictError(
                    str(staged["target_path"]),
                    str(expected_hash),
                    current_hash,
                )

    def _verify_step_precondition_again(
        self,
        journal: Mapping[str, Any],
        staged: Mapping[str, Any],
    ) -> None:
        index = _strict_int(staged["index"], field_name="staged_objects.index")
        before_images = journal.get("before_images", [])
        before = next(
            (
                item
                for item in before_images
                if isinstance(item, Mapping) and item.get("index") == index
            ),
            None,
        )
        if before is None:
            raise CommitValidationError(f"missing before image for step {index}")
        target = self._target_path(str(staged["target_path"]))
        current_hash = sha256_file(target) if target.is_file() else MISSING_CONTENT_HASH
        before_hash = str(before.get("content_hash", ""))
        desired_hash = str(staged["content_hash"])
        if current_hash not in {before_hash, desired_hash}:
            raise CommitConflictError(
                f"target changed while commit was applying: {staged['target_path']}"
            )

    def _verify_materialized_step(self, staged: Mapping[str, Any]) -> None:
        target = self._target_path(str(staged["target_path"]))
        if not target.is_file() or sha256_file(target) != staged["content_hash"]:
            raise CommitRecoveryError(
                f"materialized target no longer matches its applied checkpoint: {staged['target_path']}"
            )

    def _validate_control_preconditions(self, journal: Mapping[str, Any]) -> None:
        with self._connect() as connection:
            for staged in journal["staged_objects"]:
                expected_hash = staged.get("expected_content_hash")
                if expected_hash is None:
                    continue
                row = connection.execute(
                    "SELECT content_hash FROM active_targets WHERE target_path = ?",
                    (staged["target_path"],),
                ).fetchone()
                active_hash = str(row["content_hash"]) if row is not None else MISSING_CONTENT_HASH
                if active_hash != expected_hash:
                    raise CommitCasConflictError(
                        str(staged["target_path"]),
                        str(expected_hash),
                        active_hash,
                    )

    def _record_control_commit(self, journal: Mapping[str, Any]) -> dict[str, Any]:
        committed_at = now_iso()
        plan_json = _canonical_json(_mapping(journal.get("plan"), field_name="journal.plan"))
        receipt_json = _canonical_json(
            _mapping(journal.get("receipt_payload"), field_name="journal.receipt_payload")
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    "SELECT * FROM commits WHERE commit_id = ?",
                    (journal["commit_id"],),
                ).fetchone()
                if existing is not None:
                    record = self._commit_row_to_dict(existing)
                    self._assert_same_journal(record, journal)
                    connection.rollback()
                    return record

                existing_receipt = connection.execute(
                    "SELECT proposal_payload_hash, commit_id, receipt_json, committed_at "
                    "FROM proposal_receipts WHERE proposal_id = ?",
                    (journal["proposal_id"],),
                ).fetchone()
                if existing_receipt is not None:
                    if existing_receipt["proposal_payload_hash"] != journal["proposal_payload_hash"]:
                        raise CommitConflictError(
                            f"proposal {journal['proposal_id']} has a different committed payload hash"
                        )
                    connection.rollback()
                    return self._read_commit_record(str(existing_receipt["commit_id"])) or {}

                for staged in journal["staged_objects"]:
                    expected_hash = staged.get("expected_content_hash")
                    if expected_hash is None:
                        continue
                    row = connection.execute(
                        "SELECT content_hash FROM active_targets WHERE target_path = ?",
                        (staged["target_path"],),
                    ).fetchone()
                    active_hash = str(row["content_hash"]) if row is not None else MISSING_CONTENT_HASH
                    if active_hash != expected_hash:
                        raise CommitCasConflictError(
                            str(staged["target_path"]),
                            str(expected_hash),
                            active_hash,
                        )

                connection.execute(
                    "INSERT INTO commits ("
                    "commit_id, plan_hash, proposal_id, proposal_payload_hash, state, "
                    "plan_json, receipt_json, journal_path, committed_at"
                    ") VALUES (?, ?, ?, ?, 'committed', ?, ?, ?, ?)",
                    (
                        journal["commit_id"],
                        journal["plan_hash"],
                        journal["proposal_id"],
                        journal["proposal_payload_hash"],
                        plan_json,
                        receipt_json,
                        self.journal_path(str(journal["commit_id"])).relative_to(self.team_root).as_posix(),
                        committed_at,
                    ),
                )
                connection.execute(
                    "INSERT INTO proposal_receipts ("
                    "proposal_id, proposal_payload_hash, commit_id, receipt_json, committed_at"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (
                        journal["proposal_id"],
                        journal["proposal_payload_hash"],
                        journal["commit_id"],
                        receipt_json,
                        committed_at,
                    ),
                )
                connection.execute(
                    "DELETE FROM prepared_proposals "
                    "WHERE proposal_id = ? AND commit_id = ?",
                    (journal["proposal_id"], journal["commit_id"]),
                )
                for staged in journal["staged_objects"]:
                    connection.execute(
                        "INSERT INTO committed_objects ("
                        "commit_id, step_index, target_path, object_path, "
                        "content_hash, size, role, immutable"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            journal["commit_id"],
                            staged["index"],
                            staged["target_path"],
                            staged["committed_object_path"],
                            staged["content_hash"],
                            staged["size"],
                            staged["role"],
                            1 if staged.get("immutable") is True else 0,
                        ),
                    )
                    connection.execute(
                        "INSERT INTO active_targets ("
                        "target_path, commit_id, content_hash, size, role, committed_at"
                        ") VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(target_path) DO UPDATE SET "
                        "commit_id=excluded.commit_id, content_hash=excluded.content_hash, "
                        "size=excluded.size, role=excluded.role, committed_at=excluded.committed_at",
                        (
                            staged["target_path"],
                            journal["commit_id"],
                            staged["content_hash"],
                            staged["size"],
                            staged["role"],
                            committed_at,
                        ),
                    )
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise

        record = self._read_commit_record(str(journal["commit_id"]))
        if record is None:
            raise CommitRecoveryError("control transaction committed without a readable commit record")
        return record

    def _finalize_from_control_record(
        self,
        journal: dict[str, Any],
        control_record: Mapping[str, Any],
    ) -> dict[str, Any]:
        self._assert_same_journal(control_record, journal)
        staging_path = (self.staging_root / str(journal["commit_id"])).resolve()
        if (
            journal.get("state") == "committed"
            and journal.get("cleanup_completed_at")
            and not staging_path.exists()
        ):
            if journal.get("receipt_payload") != control_record.get("receipt_payload"):
                raise CommitRecoveryError(
                    f"journal {journal['commit_id']} receipt differs from its committed control record"
                )
            return journal
        journal["state"] = "committed"
        journal["committed_at"] = str(control_record["committed_at"])
        journal["receipt_payload"] = _json_clone(control_record["receipt_payload"])
        journal["terminal_receipt_replayed_at"] = now_iso()
        self._write_journal(journal)
        self._inject("before_cleanup", commit_id=journal["commit_id"])
        self._remove_staging(str(journal["commit_id"]))
        journal["cleanup_completed_at"] = now_iso()
        self._write_journal(journal)
        self._inject("after_cleanup", commit_id=journal["commit_id"])
        return journal

    def _finalize_deduplicated_journal(
        self,
        journal: dict[str, Any],
        proposal_receipt: Mapping[str, Any],
    ) -> dict[str, Any]:
        journal["state"] = "committed"
        journal["committed_at"] = proposal_receipt["committed_at"]
        journal["receipt_payload"] = _json_clone(proposal_receipt["receipt_payload"])
        journal["deduplicated_from_commit_id"] = proposal_receipt["commit_id"]
        journal["recovery_decision"] = "replay_same_proposal_receipt"
        self._write_journal(journal)
        self._release_prepared_reservation(journal)
        self._remove_staging(str(journal["commit_id"]))
        journal["cleanup_completed_at"] = now_iso()
        self._write_journal(journal)
        return journal

    def _verify_deduplicated_journal(
        self,
        journal: dict[str, Any],
        source_record: Mapping[str, Any],
    ) -> dict[str, Any]:
        if journal.get("proposal_id") != source_record.get("proposal_id"):
            raise CommitRecoveryError(
                f"deduplicated journal {journal.get('commit_id')} references another Proposal"
            )
        if journal.get("proposal_payload_hash") != source_record.get("proposal_payload_hash"):
            raise CommitConflictError(
                f"deduplicated journal {journal.get('commit_id')} has a different Proposal hash"
            )
        if journal.get("receipt_payload") != source_record.get("receipt_payload"):
            raise CommitRecoveryError(
                f"deduplicated journal {journal.get('commit_id')} receipt does not match its source"
            )
        self._release_prepared_reservation(journal)
        self._remove_staging(str(journal["commit_id"]))
        if not journal.get("cleanup_completed_at"):
            journal["cleanup_completed_at"] = now_iso()
            self._write_journal(journal)
        return journal

    def _discard_prepared_locked(
        self,
        journal: dict[str, Any],
        *,
        reason: str,
    ) -> dict[str, Any]:
        self._rollback_materialized_steps(journal)
        journal["state"] = "discarded"
        journal["recovery_decision"] = "discard_invalid_staging"
        journal["discard_reason"] = reason
        journal["discarded_at"] = now_iso()
        self._write_journal(journal)
        self._release_prepared_reservation(journal)
        self._remove_staging(str(journal["commit_id"]))
        self._remove_uncommitted_objects(str(journal["commit_id"]))
        return journal

    def _rollback_materialized_steps(self, journal: dict[str, Any]) -> None:
        if not journal.get("before_images"):
            # The before-image checkpoint is durable before the first replace.
            # Without it, this transaction cannot have materialized a step.
            return
        before_by_index = {
            item.get("index"): item
            for item in journal.get("before_images", [])
            if isinstance(item, Mapping)
        }
        rolled_back = {
            item.get("index")
            for item in journal.get("rollback_steps", [])
            if isinstance(item, Mapping)
        }
        for staged in reversed(journal.get("staged_objects", [])):
            if not isinstance(staged, Mapping):
                continue
            index = staged.get("index")
            if index in rolled_back:
                continue
            target = self._target_path(str(staged.get("target_path", "")))
            current_hash = sha256_file(target) if target.is_file() else MISSING_CONTENT_HASH
            desired_hash = str(staged.get("content_hash", ""))
            before = before_by_index.get(index)
            if current_hash != desired_hash:
                continue
            if before is None:
                raise CommitRecoveryError(
                    f"cannot discard partially applied step {index}: no durable before image"
                )
            if before.get("existed") is True:
                backup_path = self._internal_path(str(before.get("staged_path", "")))
                expected_hash = str(before.get("content_hash", ""))
                if not backup_path.is_file() or sha256_file(backup_path) != expected_hash:
                    raise CommitRecoveryError(
                        f"cannot restore before image for {staged.get('target_path')}"
                    )
                self._atomic_copy_file(backup_path, target)
            else:
                try:
                    target.unlink()
                except FileNotFoundError:
                    pass
            journal.setdefault("rollback_steps", []).append(
                {
                    "index": index,
                    "target_path": staged.get("target_path"),
                    "rolled_back_at": now_iso(),
                }
            )
            self._write_journal(journal)

    def _ensure_committed_journal_from_plan(
        self,
        plan: CommitPlan,
        control_record: Mapping[str, Any],
    ) -> dict[str, Any]:
        path = self.journal_path(plan.commit_id)
        if path.exists():
            journal = self._read_journal_path(path)
            return self._finalize_from_control_record(journal, control_record)
        journal = {
            "schema_version": JOURNAL_SCHEMA_VERSION,
            "commit_id": plan.commit_id,
            "plan_hash": plan.plan_hash,
            "proposal_id": plan.proposal_id,
            "proposal_payload_hash": plan.proposal_payload_hash,
            "state": "committed",
            "recovery_decision": "reconstruct_committed_journal",
            "plan": plan.to_dict(include_content=False),
            "staged_objects": [
                {"index": index, **item.to_dict(include_content=False), "staged_path": ""}
                for index, item in enumerate(plan.objects)
            ],
            "before_images": [],
            "applied_steps": [],
            "rollback_steps": [],
            "receipt_payload": _json_clone(control_record["receipt_payload"]),
            "prepared_at": "",
            "committed_at": control_record["committed_at"],
            "cleanup_completed_at": now_iso(),
        }
        self._write_journal(journal)
        return journal

    def _write_deduplicated_journal(
        self,
        plan: CommitPlan,
        proposal_receipt: Mapping[str, Any],
    ) -> dict[str, Any]:
        path = self.journal_path(plan.commit_id)
        if path.exists():
            journal = self._read_journal_path(path)
            if journal.get("plan_hash") != plan.plan_hash:
                raise CommitConflictError(
                    f"commit id {plan.commit_id} already belongs to a different plan hash"
                )
        else:
            journal = {
                "schema_version": JOURNAL_SCHEMA_VERSION,
                "commit_id": plan.commit_id,
                "plan_hash": plan.plan_hash,
                "proposal_id": plan.proposal_id,
                "proposal_payload_hash": plan.proposal_payload_hash,
                "plan": plan.to_dict(include_content=False),
                "staged_objects": [],
                "before_images": [],
                "applied_steps": [],
                "rollback_steps": [],
                "receipt_payload": {},
                "prepared_at": "",
                "committed_at": "",
                "cleanup_completed_at": "",
            }
        return self._finalize_deduplicated_journal(journal, proposal_receipt)

    def _validate_journal_shape(self, journal: Mapping[str, Any]) -> None:
        if journal.get("schema_version") != JOURNAL_SCHEMA_VERSION:
            raise CommitValidationError("unsupported generated commit journal schema")
        commit_id = str(journal.get("commit_id", ""))
        _validate_id(commit_id, field_name="journal.commit_id")
        _validate_digest(str(journal.get("plan_hash", "")), field_name="journal.plan_hash")
        _validate_id(str(journal.get("proposal_id", "")), field_name="journal.proposal_id")
        _validate_digest(
            str(journal.get("proposal_payload_hash", "")),
            field_name="journal.proposal_payload_hash",
        )
        plan = CommitPlan.from_dict(_mapping(journal.get("plan"), field_name="journal.plan"))
        if plan.commit_id != commit_id or plan.plan_hash != journal.get("plan_hash"):
            raise CommitValidationError("journal plan identity does not match the journal envelope")
        if plan.proposal_id != journal.get("proposal_id"):
            raise CommitValidationError("journal proposal id does not match its plan")
        if plan.proposal_payload_hash != journal.get("proposal_payload_hash"):
            raise CommitValidationError("journal Proposal hash does not match its plan")

    def _read_journal_path(self, path: Path) -> dict[str, Any]:
        value = self._read_json(path)
        if not isinstance(value, dict):
            raise CommitValidationError(f"commit journal is not a JSON object: {path}")
        self._validate_journal_shape(value)
        return value

    def _write_journal(self, journal: Mapping[str, Any]) -> None:
        self._validate_journal_shape(journal)
        self._atomic_write_json(self.journal_path(str(journal["commit_id"])), journal)

    def _read_commit_record(self, commit_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM commits WHERE commit_id = ?",
                (commit_id,),
            ).fetchone()
        return self._commit_row_to_dict(row) if row is not None else None

    def _read_prepared_reservation(self, proposal_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT proposal_id, proposal_payload_hash, commit_id, plan_hash, prepared_at "
                "FROM prepared_proposals WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def _reserve_prepared(self, journal: Mapping[str, Any]) -> None:
        proposal_id = str(journal["proposal_id"])
        payload_hash = str(journal["proposal_payload_hash"])
        commit_id = str(journal["commit_id"])
        plan_hash = str(journal["plan_hash"])
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT proposal_payload_hash, commit_id, plan_hash "
                    "FROM prepared_proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if row is not None:
                    if row["proposal_payload_hash"] != payload_hash:
                        raise CommitConflictError(
                            f"proposal {proposal_id} is prepared with a different payload hash"
                        )
                    if row["commit_id"] != commit_id or row["plan_hash"] != plan_hash:
                        raise CommitConflictError(
                            f"proposal {proposal_id} is already reserved by commit {row['commit_id']}"
                        )
                    connection.rollback()
                    return
                connection.execute(
                    "INSERT INTO prepared_proposals ("
                    "proposal_id, proposal_payload_hash, commit_id, plan_hash, prepared_at"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (proposal_id, payload_hash, commit_id, plan_hash, now_iso()),
                )
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise

    def _release_prepared_reservation(self, journal: Mapping[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM prepared_proposals WHERE proposal_id = ? AND commit_id = ?",
                (journal.get("proposal_id", ""), journal.get("commit_id", "")),
            )
            connection.commit()

    @staticmethod
    def _commit_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "commit_id": row["commit_id"],
            "plan_hash": row["plan_hash"],
            "proposal_id": row["proposal_id"],
            "proposal_payload_hash": row["proposal_payload_hash"],
            "state": row["state"],
            "plan": json.loads(row["plan_json"]),
            "receipt_payload": json.loads(row["receipt_json"]),
            "journal_path": row["journal_path"],
            "committed_at": row["committed_at"],
        }

    @staticmethod
    def _assert_same_plan(control_record: Mapping[str, Any], plan: CommitPlan) -> None:
        if control_record.get("plan_hash") != plan.plan_hash:
            raise CommitConflictError(
                f"commit id {plan.commit_id} already belongs to a different plan hash"
            )
        if control_record.get("proposal_payload_hash") != plan.proposal_payload_hash:
            raise CommitConflictError(
                f"commit id {plan.commit_id} already belongs to a different Proposal hash"
            )

    @staticmethod
    def _assert_same_journal(
        control_record: Mapping[str, Any],
        journal: Mapping[str, Any],
    ) -> None:
        if control_record.get("plan_hash") != journal.get("plan_hash"):
            raise CommitConflictError(
                f"commit id {journal.get('commit_id')} has conflicting durable plan hashes"
            )
        if control_record.get("proposal_payload_hash") != journal.get("proposal_payload_hash"):
            raise CommitConflictError(
                f"commit id {journal.get('commit_id')} has conflicting Proposal hashes"
            )

    def _initialize_control_db(self) -> None:
        ensure_runtime_sqlite_wal(self.control_db_path)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                for statement in sqlite_schema_statements(
                    """
                CREATE TABLE IF NOT EXISTS coordinator_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS commits (
                    commit_id TEXT PRIMARY KEY,
                    plan_hash TEXT NOT NULL,
                    proposal_id TEXT NOT NULL,
                    proposal_payload_hash TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state = 'committed'),
                    plan_json TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    journal_path TEXT NOT NULL,
                    committed_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS commits_proposal_id
                    ON commits(proposal_id);
                CREATE TABLE IF NOT EXISTS proposal_receipts (
                    proposal_id TEXT PRIMARY KEY,
                    proposal_payload_hash TEXT NOT NULL,
                    commit_id TEXT NOT NULL UNIQUE,
                    receipt_json TEXT NOT NULL,
                    committed_at TEXT NOT NULL,
                    FOREIGN KEY(commit_id) REFERENCES commits(commit_id)
                );
                CREATE TABLE IF NOT EXISTS prepared_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    proposal_payload_hash TEXT NOT NULL,
                    commit_id TEXT NOT NULL UNIQUE,
                    plan_hash TEXT NOT NULL,
                    prepared_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS committed_objects (
                    commit_id TEXT NOT NULL,
                    step_index INTEGER NOT NULL,
                    target_path TEXT NOT NULL,
                    object_path TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    immutable INTEGER NOT NULL,
                    PRIMARY KEY(commit_id, step_index),
                    UNIQUE(commit_id, target_path),
                    FOREIGN KEY(commit_id) REFERENCES commits(commit_id)
                );
                CREATE TABLE IF NOT EXISTS active_targets (
                    target_path TEXT PRIMARY KEY,
                    commit_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    committed_at TEXT NOT NULL,
                    FOREIGN KEY(commit_id) REFERENCES commits(commit_id)
                );
                    """
                ):
                    connection.execute(statement)
                row = connection.execute(
                    "SELECT value FROM coordinator_metadata WHERE key = 'schema_version'"
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO coordinator_metadata(key, value) VALUES ('schema_version', ?)",
                        (str(CONTROL_SCHEMA_VERSION),),
                    )
                elif row["value"] != str(CONTROL_SCHEMA_VERSION):
                    raise CommitValidationError(
                        f"unsupported coordinator control schema version: {row['value']}"
                    )
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = open_runtime_sqlite(
            self.control_db_path,
            foreign_keys=True,
        )
        connection.isolation_level = None
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _coordinator_lock(self) -> Iterator[None]:
        with self._thread_lock:
            started = time.monotonic()
            file_descriptor: int | None = None
            while file_descriptor is None:
                try:
                    file_descriptor = os.open(
                        self.lock_path,
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    )
                    os.write(file_descriptor, str(os.getpid()).encode("ascii"))
                    os.fsync(file_descriptor)
                except FileExistsError:
                    if self._remove_stale_lock():
                        continue
                    if time.monotonic() - started >= self.lock_timeout:
                        raise TimeoutError(f"commit coordinator lock timeout: {self.lock_path}")
                    time.sleep(0.025)
            try:
                yield
            finally:
                if file_descriptor is not None:
                    os.close(file_descriptor)
                try:
                    self.lock_path.unlink()
                except FileNotFoundError:
                    pass

    def _remove_stale_lock(self) -> bool:
        try:
            raw = self.lock_path.read_text(encoding="ascii").strip()
            owner_pid = int(raw)
        except (FileNotFoundError, OSError, ValueError):
            owner_pid = -1
            try:
                age_seconds = max(0.0, time.time() - self.lock_path.stat().st_mtime)
            except FileNotFoundError:
                return True
            # A second process can observe the lock between O_EXCL creation and
            # the owner PID write.  Only an invalid lock old enough to outlive a
            # normal acquisition attempt is stale.
            if age_seconds < max(5.0, self.lock_timeout):
                return False
        if owner_pid > 0 and _pid_is_running(owner_pid):
            return False
        try:
            self.lock_path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def _target_path(self, relative_path: str) -> Path:
        normalized = normalize_target_path(relative_path)
        if normalized == "transactions/generated-commits" or normalized.startswith(
            "transactions/generated-commits/"
        ):
            raise CommitValidationError("commit objects cannot overwrite coordinator internals")
        target = (self.team_root / Path(*PurePosixPath(normalized).parts)).resolve()
        if not target.is_relative_to(self.team_root):
            raise CommitValidationError(f"target path escapes the team root: {relative_path!r}")
        return target

    def _internal_path(self, relative_path: str) -> Path:
        normalized = normalize_target_path(relative_path)
        path = (self.team_root / Path(*PurePosixPath(normalized).parts)).resolve()
        if not path.is_relative_to(self.transaction_root.resolve()):
            raise CommitValidationError("coordinator internal path escapes transaction root")
        return path

    def _committed_object_path(
        self,
        commit_id: str,
        index: int,
        content_hash: str,
    ) -> Path:
        _validate_id(commit_id, field_name="commit_id")
        _validate_digest(content_hash, field_name="content_hash")
        if index < 0:
            raise CommitValidationError("committed object index must be non-negative")
        path = (
            self.committed_object_root
            / commit_id
            / f"{index:04d}-{content_hash.removeprefix('sha256:')}.blob"
        ).resolve()
        if not path.is_relative_to(self.committed_object_root.resolve()):
            raise CommitValidationError("committed object path escapes its object store")
        return path

    def _remove_staging(self, commit_id: str) -> None:
        _validate_id(commit_id, field_name="commit_id")
        path = (self.staging_root / commit_id).resolve()
        if not path.is_relative_to(self.staging_root.resolve()):
            raise CommitValidationError("staging path escapes coordinator staging root")
        if path.exists():
            self._remove_tree(path)

    def _remove_uncommitted_objects(self, commit_id: str) -> None:
        if self._read_commit_record(commit_id) is not None:
            raise CommitRecoveryError(
                f"refusing to remove objects for committed transaction {commit_id}"
            )
        path = (self.committed_object_root / commit_id).resolve()
        if not path.is_relative_to(self.committed_object_root.resolve()):
            raise CommitValidationError("committed object path escapes its object store")
        if path.exists():
            self._remove_tree(path)

    @staticmethod
    def _remove_tree(path: Path) -> None:
        shutil.rmtree(path)

    def _atomic_write_json(self, path: Path, value: Mapping[str, Any]) -> None:
        self._atomic_write_bytes(path, _pretty_json_bytes(value))

    def _atomic_write_bytes(self, path: Path, content: bytes, *, replace: bool = True) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not replace and path.is_file():
            if path.stat().st_size == len(content) and sha256_file(path) == sha256_bytes(content):
                return
            raise CommitConflictError(f"staged immutable file already differs: {path}")
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            _atomic_replace(temporary, path)
            _fsync_directory(path.parent)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    def _atomic_copy_file(self, source: Path, target: Path, *, replace: bool = True) -> None:
        if not source.is_file():
            raise CommitValidationError(f"atomic copy source is missing: {source}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if not replace and target.is_file():
            if target.stat().st_size == source.stat().st_size and sha256_file(target) == sha256_file(source):
                return
            raise CommitConflictError(f"staged immutable file already differs: {target}")
        temporary = target.with_name(
            f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            with source.open("rb") as input_handle, temporary.open("xb") as output_handle:
                shutil.copyfileobj(input_handle, output_handle, length=1024 * 1024)
                output_handle.flush()
                os.fsync(output_handle.fileno())
            _atomic_replace(temporary, target)
            _fsync_directory(target.parent)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    @staticmethod
    def _read_json(path: Path) -> Any:
        try:
            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise CommitValidationError(f"cannot read durable JSON file {path}: {exc}") from exc

    def _inject(self, point: str, **context: Any) -> None:
        if point not in FAULT_POINTS:
            raise AssertionError(f"unknown commit fault point: {point}")
        injector = self.fault_injector
        if injector is None:
            return
        safe_context = _json_clone(context)
        try:
            signature = inspect.signature(injector)
            signature.bind(point, safe_context)
        except (TypeError, ValueError):
            injector(point)
            return
        injector(point, safe_context)


def normalize_target_path(value: str) -> str:
    if not isinstance(value, str):
        raise CommitValidationError("target_path must be a string")
    if not value or value != value.strip() or "\x00" in value:
        raise CommitValidationError(f"invalid target path: {value!r}")
    raw = value.replace("\\", "/")
    windows_path = PureWindowsPath(value)
    posix_path = PurePosixPath(raw)
    if windows_path.drive or windows_path.root or posix_path.is_absolute():
        raise CommitValidationError(f"target path must be relative: {value!r}")
    if any(part in {"", ".", ".."} for part in posix_path.parts):
        raise CommitValidationError(f"target path contains an unsafe segment: {value!r}")
    for part in posix_path.parts:
        if any(character in part for character in '<>:"|?*') or part.endswith((" ", ".")):
            raise CommitValidationError(f"target path is not portable: {value!r}")
        if part.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
            raise CommitValidationError(f"target path uses a reserved device name: {value!r}")
    normalized = posix_path.as_posix()
    if normalized in {"", "."}:
        raise CommitValidationError(f"target path must name a file: {value!r}")
    return normalized


def _normalize_target_prefix(value: str) -> str:
    raw = str(value).replace("\\", "/").rstrip("/")
    normalized_marker = normalize_target_path(raw + "/retention-marker")
    return normalized_marker.rsplit("/", 1)[0] + "/"


def sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _validate_id(value: str, *, field_name: str) -> None:
    if (
        not isinstance(value, str)
        or not _ID_PATTERN.fullmatch(value)
        or value.endswith(".")
        or value.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES
    ):
        raise CommitValidationError(f"{field_name} must be an opaque safe identifier")


def _validate_digest(value: str, *, field_name: str) -> None:
    if not isinstance(value, str) or not _SHA256_PATTERN.fullmatch(value):
        raise CommitValidationError(f"{field_name} must be a lowercase sha256 digest")


def _validate_expected_hash(value: str) -> None:
    if value != MISSING_CONTENT_HASH:
        _validate_digest(value, field_name="expected_content_hash")


def _strict_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CommitValidationError(f"{field_name} must be an integer")
    return value


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CommitValidationError("expected_content_hash must be a string or null")
    return value


def _mapping(value: Any, *, field_name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CommitValidationError(f"{field_name} must be a JSON object")
    return dict(value)


def _json_clone(value: Any) -> Any:
    try:
        return json.loads(_canonical_json(value))
    except (TypeError, ValueError) as exc:
        raise CommitValidationError(f"value is not JSON serializable: {exc}") from exc


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _canonical_json_bytes(value: Any) -> bytes:
    return _canonical_json(value).encode("utf-8")


def _pretty_json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _atomic_replace(source: Path, target: Path) -> None:
    for attempt in range(80):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 79:
                raise
            time.sleep(min(0.05, 0.001 * (attempt + 1)))


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _pid_is_running(pid: int) -> bool:
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # On Windows ``os.kill(pid, 0)`` is not a harmless existence probe: a
        # non-console signal can call TerminateProcess.  Query a process handle
        # instead and never mutate the lock owner's process.
        import ctypes

        process_query_limited_information = 0x1000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        open_process.restype = ctypes.c_void_p
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
        handle = open_process(process_query_limited_information, False, pid)
        if handle:
            close_handle(handle)
            return True
        # Access denied still proves that the process exists.  Invalid
        # parameter is the normal result for a PID that no longer exists.
        return ctypes.get_last_error() == 5
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _recovery_result(journal: Mapping[str, Any], action: str) -> dict[str, Any]:
    return {
        "commit_id": journal.get("commit_id", ""),
        "state": journal.get("state", ""),
        "recovery_action": action,
        "receipt_payload": _json_clone(journal.get("receipt_payload", {})),
    }


__all__ = [
    "CONTROL_SCHEMA_VERSION",
    "FAULT_POINTS",
    "JOURNAL_SCHEMA_VERSION",
    "MISSING_CONTENT_HASH",
    "CentralCommitCoordinator",
    "CommitCasConflictError",
    "CommitConflictError",
    "CommitCoordinatorError",
    "CommitNotPreparedError",
    "CommitObject",
    "CommitPlan",
    "CommitRecoveryError",
    "CommitValidationError",
    "InjectedCommitFault",
    "compute_generation_digest",
    "normalize_target_path",
    "sha256_bytes",
    "sha256_file",
]
