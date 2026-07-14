from __future__ import annotations

from pathlib import Path
from typing import Any

from .models import GeneratedContentRevision
from .serde import generated_content_revision_from_dict
from .storage import JsonStore
from .utils import now_iso, sha256_text, to_plain


GENERATED_HISTORY_LIMIT = 100
GENERATED_HISTORY_SCHEMA_VERSION = "generated_content_history.v2"


def persist_bounded_generated_revision(
    store: JsonStore,
    root: Path,
    revision: GeneratedContentRevision,
    *,
    replace_latest: bool = False,
) -> dict[str, Any]:
    """Persist only the current and immediately previous full snapshots.

    The compact history file is informational and never participates in recovery
    or revision progression. Callers must already hold the store lock.
    """

    if revision.revision < 1:
        raise ValueError("generated_revision_must_be_positive")
    actual_hash = sha256_text(revision.content)
    if revision.content_hash and revision.content_hash != actual_hash:
        raise ValueError("generated_content_hash_mismatch")
    revision.content_hash = actual_hash
    metadata = revision_metadata(revision)
    latest_metadata = store.read_json(root / "latest.json", None)

    if replace_latest:
        remove_snapshot(root, "previous")
        store.write_text(root / "latest.md", revision.content)
        store.write_json(root / "latest.json", metadata)
        write_compact_generated_history(store, root, metadata)
        return bounded_persist_result(revision, root, "restored")

    if latest_metadata:
        latest_revision = int(latest_metadata.get("revision", 0) or 0)
        latest_hash = str(latest_metadata.get("content_hash", ""))
        if revision.revision < latest_revision:
            raise ValueError("generated_revision_out_of_order")
        if revision.revision == latest_revision:
            if latest_hash != revision.content_hash:
                raise ValueError("generated_revision_conflict")
            existing_content = store.read_text(root / "latest.md", "")
            repaired = sha256_text(existing_content) != revision.content_hash
            if repaired:
                store.write_text(root / "latest.md", revision.content)
            store.write_json(root / "latest.json", metadata)
            write_compact_generated_history(store, root, metadata)
            return bounded_persist_result(revision, root, "repaired" if repaired else "noop")
        if revision.parent_revision != latest_revision or revision.base_content_hash != latest_hash:
            raise ValueError("generated_revision_parent_mismatch")
        latest_content = store.read_text(root / "latest.md", "")
        if not latest_content or sha256_text(latest_content) != latest_hash:
            raise ValueError("generated_latest_content_corrupt")
        store.write_text(root / "previous.md", latest_content)
        store.write_json(root / "previous.json", latest_metadata)
    elif revision.revision != 1 or revision.parent_revision != 0 or revision.base_content_hash:
        raise ValueError("generated_initial_revision_invalid")

    store.write_text(root / "latest.md", revision.content)
    store.write_json(root / "latest.json", metadata)
    write_compact_generated_history(store, root, metadata)
    return bounded_persist_result(revision, root, "stored")


def read_bounded_generated_revision(
    store: JsonStore,
    root: Path,
    revision: int = 0,
) -> GeneratedContentRevision | None:
    latest_metadata = store.read_json(root / "latest.json", None)
    if not latest_metadata:
        return None
    latest_revision = int(latest_metadata.get("revision", 0) or 0)
    if revision <= 0 or revision == latest_revision:
        slot = "latest"
        metadata = latest_metadata
    else:
        slot = "previous"
        metadata = store.read_json(root / "previous.json", None)
        if not metadata or int(metadata.get("revision", 0) or 0) != revision:
            return None
    content = store.read_text(root / f"{slot}.md", "")
    if not content or sha256_text(content) != metadata.get("content_hash"):
        return None
    return generated_content_revision_from_dict({**metadata, "content": content})


def list_bounded_generated_revisions(store: JsonStore, root: Path) -> list[dict[str, Any]]:
    revisions: list[dict[str, Any]] = []
    for slot in ("previous", "latest"):
        metadata = store.read_json(root / f"{slot}.json", None)
        content = store.read_text(root / f"{slot}.md", "")
        if not metadata or not content or sha256_text(content) != metadata.get("content_hash"):
            continue
        revisions.append({**metadata, "snapshot": slot})
    return sorted(revisions, key=lambda value: int(value.get("revision", 0) or 0))


def revision_metadata(revision: GeneratedContentRevision) -> dict[str, Any]:
    metadata = to_plain(revision)
    metadata.pop("content", None)
    return metadata


def write_compact_generated_history(store: JsonStore, root: Path, metadata: dict[str, Any]) -> None:
    path = root / "history.json"
    current = store.read_json(path, {"entries": []})
    entries_by_revision = {
        int(item.get("revision", 0) or 0): dict(item)
        for item in current.get("entries", [])
        if isinstance(item, dict) and int(item.get("revision", 0) or 0) > 0
    }
    entry = {
        "revision": int(metadata.get("revision", 0) or 0),
        "parent_revision": int(metadata.get("parent_revision", 0) or 0),
        "content_hash": str(metadata.get("content_hash", "")),
        "base_content_hash": str(metadata.get("base_content_hash", "")),
        "governance_run_id": str(metadata.get("governance_run_id", "")),
        "proposal_id": str(dict(metadata.get("coverage", {})).get("proposal_id", "")),
        "source_hashes": list(metadata.get("source_hashes", [])),
        "artifact_ref_count": len(metadata.get("artifact_refs", [])),
        "generated_at": str(metadata.get("generated_at", "")),
    }
    entries_by_revision[entry["revision"]] = entry
    entries = [entries_by_revision[key] for key in sorted(entries_by_revision)][-GENERATED_HISTORY_LIMIT:]
    store.write_json(
        path,
        {
            "schema_version": GENERATED_HISTORY_SCHEMA_VERSION,
            "resource_id": str(metadata.get("resource_id", "")),
            "latest_revision": int(metadata.get("revision", 0) or 0),
            "entry_limit": GENERATED_HISTORY_LIMIT,
            "entries": entries,
            "updated_at": now_iso(),
            "full_historical_bodies_stored": False,
        },
    )


def remove_snapshot(root: Path, slot: str) -> None:
    for suffix in ("md", "json"):
        try:
            (root / f"{slot}.{suffix}").unlink()
        except FileNotFoundError:
            pass


def bounded_persist_result(
    revision: GeneratedContentRevision,
    root: Path,
    status: str,
) -> dict[str, Any]:
    return {
        "status": status,
        "resource_id": revision.resource_id,
        "revision": revision.revision,
        "content_hash": revision.content_hash,
        "content_path": str(root / "latest.md"),
        "snapshot_layout": "latest_previous_v1",
    }
