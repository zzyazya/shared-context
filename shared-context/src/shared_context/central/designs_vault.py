"""MD-First Design Evolution repository and lightweight proposal queue (v4).

Replaces the 10,500-line ``generated_assets.py`` + ``commit_coordinator.py``
machinery with ``MarkdownVault``:
- Every canonical design evolution document lives as a clean, human-readable
  ``.md`` file under ``team-broker/designs/<project_id>/<slug>__<id>.md``.
- Admins can inspect, edit, or delete any design ``.md`` directly on disk.
- ``_index.sqlite3`` is a disposable cache that auto-reconciles or rebuilds.
- Keeps full wire compatibility with ``plugin/design_thinking`` sync and
  ``central/design_strategy.py`` + ``central/design_canonical.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import threading
import time
import uuid
from typing import Any, Mapping, Protocol, Sequence

from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernanceAuthorizationError,
    GovernanceConflictError,
)
from ..contracts.paths import ContextPaths
from ..contracts.playbooks import (
    DESIGN_VAULT_SCHEMA_VERSION,
    render_markdown_document,
    safe_doc_slug,
    safe_path_segment,
    validate_doc_id,
)
from ..contracts.selectors import validate_exact_resource_selector
from ..contracts.storage import JsonStore, atomic_write_bytes
from ..contracts.text_quality import require_clean_canonical_text
from ..contracts.utils import now_iso, sha256_text
from .markdown_vault import (
    MarkdownVault,
    VaultConflictError,
    VaultDocument,
    VaultNotFoundError,
)


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")
_READ_OPERATIONS = {"summary", "search", "line_range", "full_text"}


class GeneratedAssetAuthorizationError(PermissionError):
    pass


class GeneratedAssetConflictError(RuntimeError):
    pass


class GeneratedDecisionStaleError(GeneratedAssetConflictError):
    pass


class GeneratedAssetValidationError(ValueError):
    pass


class GeneratedAssetTextQualityError(ValueError):
    pass


class GeneratedCatalogGapError(RuntimeError):
    pass


@dataclass
class GeneratedRouteDecision:
    route_decision_code: str
    engine_action: str = "create_revision"
    canonical_resource_id: str = ""
    content: str = ""
    manifest: dict[str, Any] = field(default_factory=dict)
    search_projection: dict[str, Any] = field(default_factory=dict)
    head_name: str = ""
    grant_id: str = ""
    stale_base_action: str = "conflict"
    reason: str = ""
    actual_candidate_id: str = ""
    observed_target_revision: int = 0
    observed_target_content_hash: str = ""


class GeneratedRouteStrategy(Protocol):
    route_scope: str
    supported_resource_types: frozenset[str]

    def validate_proposal(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> None: ...

    def partition_key(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> str: ...

    def candidate_ids(
        self,
        repository: "CentralDesignVaultRepository",
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> list[str]: ...

    def decide(
        self,
        proposal: Mapping[str, Any],
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
        principal: AuthenticatedPrincipal,
    ) -> GeneratedRouteDecision | Mapping[str, Any]: ...

    def finalize_commit(
        self,
        proposal: Mapping[str, Any],
        receipt: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> None: ...


def _derive_receipt_cursor(
    raw: Mapping[str, Any],
    prop: Mapping[str, Any],
    default_cursor: int = 0,
) -> int:
    explicit = int(raw.get("receipt_cursor", default_cursor) or 0)
    if explicit > 0:
        return explicit
    completed_str = str(raw.get("completed_at") or "")
    base_us = 0
    if completed_str:
        try:
            dt = datetime.fromisoformat(completed_str.replace("Z", "+00:00"))
            base_us = int(dt.timestamp() * 1_000_000)
        except ValueError:
            base_us = 0
    if base_us <= 0:
        base_us = int(time.time_ns() // 1000)
    local_rev = int(raw.get("local_revision", prop.get("local_revision", 0)) or 0)
    pid = str(raw.get("proposal_id") or prop.get("proposal_id") or "")
    tie = int(hashlib.sha256(pid.encode("utf-8")).hexdigest()[:6], 16) % 997
    return max(1, base_us + (local_rev * 1000) + tie)


def _complete_receipt(
    raw: Mapping[str, Any],
    proposal: Mapping[str, Any] | None = None,
    *,
    default_cursor: int = 0,
) -> dict[str, Any]:
    """Ensure Central receipts always satisfy client GeneratedProposalReceipt contract."""

    prop = proposal if isinstance(proposal, Mapping) else {}
    accepted_rev = int(raw.get("accepted_canonical_revision", 0) or 0)
    return {
        "proposal_id": str(raw.get("proposal_id") or prop.get("proposal_id") or ""),
        "proposal_payload_hash": str(
            raw.get("proposal_payload_hash") or prop.get("proposal_payload_hash") or ""
        ),
        "route_scope": str(raw.get("route_scope") or prop.get("route_scope") or "design_thinking"),
        "outcome": str(raw.get("outcome") or "rejected"),
        "engine_action": str(raw.get("engine_action") or "no_commit"),
        "route_decision_code": str(raw.get("route_decision_code") or "central_failed"),
        "binding_action": str(raw.get("binding_action") or "unchanged"),
        "owner_user_id": str(raw.get("owner_user_id") or prop.get("owner_user_id") or ""),
        "origin_endpoint_id": str(
            raw.get("origin_endpoint_id") or prop.get("origin_endpoint_id") or ""
        ),
        "local_resource_id": str(
            raw.get("local_resource_id") or prop.get("local_resource_id") or ""
        ),
        "local_revision": int(raw.get("local_revision", prop.get("local_revision", 0)) or 0),
        "local_content_hash": str(
            raw.get("local_content_hash") or prop.get("local_content_hash") or ""
        ),
        "canonical_resource_id": str(raw.get("canonical_resource_id") or ""),
        "accepted_canonical_revision": accepted_rev,
        "accepted_canonical_content_hash": str(
            raw.get("accepted_canonical_content_hash") or ""
        ),
        "input_base_revision": int(
            raw.get("input_base_revision", prop.get("base_canonical_revision", 0)) or 0
        ),
        "input_base_content_hash": str(
            raw.get("input_base_content_hash")
            or prop.get("base_canonical_content_hash")
            or ""
        ),
        "actual_committed_parent": int(
            raw.get("actual_committed_parent", accepted_rev) or 0
        ),
        "reason": str(raw.get("reason") or ""),
        "receipt_cursor": _derive_receipt_cursor(raw, prop, default_cursor),
        "completed_at": str(raw.get("completed_at") or now_iso()),
    }


def _json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _deduplicate_artifact_members(members: Any) -> list[dict[str, Any]]:
    """Keep only the latest entry per linked artifact identity."""
    if not isinstance(members, list):
        return []
    ordered_keys: list[tuple[str, str]] = []
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in members:
        if not isinstance(item, Mapping):
            continue
        ref = item.get("artifact_ref")
        ref_map = ref if isinstance(ref, Mapping) else {}
        view_id = str(
            item.get("canonical_view_id")
            or ref_map.get("artifact_view_id")
            or ""
        ).strip()
        resource_id = str(
            item.get("canonical_resource_id")
            or ref_map.get("artifact_id")
            or ""
        ).strip()
        binding = str(item.get("binding_display") or "").strip().replace("\\", "/")
        if view_id:
            key = ("view", view_id)
        elif resource_id:
            key = ("resource", resource_id)
        elif binding:
            key = ("binding", binding.casefold())
        else:
            continue
        if key not in by_key:
            ordered_keys.append(key)
        by_key[key] = _json_clone(dict(item))
    return [by_key[key] for key in ordered_keys][-50:]


def _slice_text_operation(
    content: str,
    *,
    operation: str,
    query: str = "",
    start_line: int = 1,
    line_count: int = 80,
) -> dict[str, Any]:
    lines = str(content or "").replace("\r\n", "\n").splitlines()
    total_lines = len(lines)
    if operation == "summary":
        preview = "\n".join(lines[:24])
        return {
            "content": preview,
            "total_lines": total_lines,
            "truncated": total_lines > 24,
        }
    if operation == "search":
        q = str(query or "").strip().casefold()
        matches: list[dict[str, Any]] = []
        for idx, line in enumerate(lines, start=1):
            if q and q in line.casefold():
                matches.append({"line": idx, "text": line[:400]})
                if len(matches) >= 40:
                    break
        return {
            "query": query,
            "matches": matches,
            "match_count": len(matches),
            "total_lines": total_lines,
            "truncated": False,
        }
    if operation == "line_range":
        s = max(1, int(start_line or 1))
        c = max(1, min(500, int(line_count or 80)))
        e = min(total_lines, s + c - 1)
        picked = lines[s - 1 : e]
        return {
            "start_line": s,
            "end_line": e,
            "line_count": len(picked),
            "lines": picked,
            "content": "\n".join(picked),
            "total_lines": total_lines,
            "truncated": e < total_lines,
        }
    # full_text
    return {
        "content": str(content or ""),
        "start_line": 1,
        "end_line": total_lines,
        "total_lines": total_lines,
        "truncated": False,
    }


class CentralDesignVaultRepository:
    """MD-First repository for canonical Design Evolution documents."""

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        scope_directory: GovernedScopeDirectory | None = None,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.team_root = self.paths.team_root
        self.store = JsonStore(self.paths)
        self.scope_directory = scope_directory
        self.vault = MarkdownVault(
            self.team_root / "designs",
            vault_name="designs",
        )
        self._queue_root = self.team_root / "designs" / "_queue"
        self._pending_root = self._queue_root / "pending"
        self._receipts_root = self._queue_root / "receipts"
        self._reviews_root = self._queue_root / "reviews"
        self._feed_path = self._queue_root / "change-feed.json"
        for d in (self._pending_root, self._receipts_root, self._reviews_root):
            d.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    @staticmethod
    def allocate_canonical_resource_id() -> str:
        return f"canonical_{uuid.uuid4().hex[:16]}"

    def _require_principal(self, principal: AuthenticatedPrincipal) -> None:
        if not isinstance(principal, AuthenticatedPrincipal) or not principal.user_id:
            raise GeneratedAssetAuthorizationError("authenticated_principal_required")

    def _authorized_scope_items(
        self,
        principal: AuthenticatedPrincipal,
        operation: str = "read",
    ) -> list[Any]:
        if self.scope_directory is None:
            return []
        snapshot = self.scope_directory.collect_authorized_governed_scopes(
            principal, operation
        )
        if isinstance(snapshot, Mapping):
            return list(snapshot.get("items", []))
        return list(snapshot)

    def _authorized_scope_refs(
        self,
        principal: AuthenticatedPrincipal,
        operation: str = "read",
    ) -> set[str]:
        refs: set[str] = set()
        for item in self._authorized_scope_items(principal, operation):
            ref = (
                str(item.get("scope_ref") or "")
                if isinstance(item, Mapping)
                else str(getattr(item, "scope_ref", "") or "")
            )
            if ref:
                refs.add(ref)
        return refs

    def _authorized_project_ids(
        self,
        principal: AuthenticatedPrincipal,
        operation: str = "read",
    ) -> set[str]:
        pids: set[str] = set()
        for item in self._authorized_scope_items(principal, operation):
            if isinstance(item, Mapping):
                st = str(item.get("scope_type") or "")
                pid = str(item.get("subject_id") or item.get("scope_id") or "")
            else:
                st = str(getattr(item, "scope_type", "") or "")
                pid = str(
                    getattr(item, "subject_id", "")
                    or getattr(item, "scope_id", "")
                    or ""
                )
            if st == "project" and pid:
                pids.add(pid)
        return pids

    def _can_access_manifest(
        self,
        principal: AuthenticatedPrincipal,
        manifest: Mapping[str, Any],
        authorized_scopes: set[str],
        authorized_projects: set[str],
        *,
        allow_archived: bool = False,
    ) -> bool:
        status = str(manifest.get("lifecycle_status") or manifest.get("status") or "active")
        if status != "active" and not allow_archived:
            return False
        owner = str(manifest.get("owner_user_id") or "")
        if owner and owner == principal.user_id:
            return True
        scope_ref = str(
            manifest.get("governed_scope_ref")
            or dict(manifest.get("acl_partition") or {}).get("scope_ref")
            or ""
        )
        if scope_ref and scope_ref in authorized_scopes:
            return True
        project_id = str(
            manifest.get("project_id") or manifest.get("governed_scope_id") or ""
        )
        scope_type = str(manifest.get("governed_scope_type") or "project")
        if scope_type == "project" and project_id and project_id in authorized_projects:
            return True
        return False

    def _doc_to_manifest(self, doc: VaultDocument) -> dict[str, Any]:
        fm = dict(doc.frontmatter)
        cid = str(fm.get("canonical_resource_id") or doc.doc_id)
        scope_ref = str(fm.get("governed_scope_ref") or "")
        project_id = str(fm.get("project_id") or fm.get("governed_scope_id") or "")
        scope_type = str(
            fm.get("governed_scope_type")
            or ("project" if (scope_ref or project_id) else "owner_private_professional")
        )
        owner = str(fm.get("owner_user_id") or "")
        partition = (
            dict(fm["acl_partition"])
            if isinstance(fm.get("acl_partition"), Mapping)
            else (
                {"kind": "project", "scope_ref": scope_ref}
                if scope_type == "project" and scope_ref
                else {"kind": "owner_private", "owner_user_id": owner}
            )
        )
        if isinstance(fm.get("artifact_members"), list):
            fm["artifact_members"] = _deduplicate_artifact_members(
                fm.get("artifact_members")
            )
        return {
            **fm,
            "id": cid,
            "canonical_resource_id": cid,
            "route_scope": str(fm.get("route_scope") or "design_thinking"),
            "resource_type": str(fm.get("resource_type") or "design_evolution"),
            "project_id": project_id,
            "governed_scope_type": scope_type,
            "governed_scope_id": str(fm.get("governed_scope_id") or project_id),
            "governed_scope_ref": scope_ref,
            "owner_user_id": owner,
            "acl_partition": partition,
            "latest_canonical_revision": int(doc.revision),
            "latest_canonical_content_hash": doc.content_sha256,
            "lifecycle_status": str(fm.get("lifecycle_status") or fm.get("status") or "active"),
            "lifecycle_epoch": int(fm.get("lifecycle_epoch") or 1),
            "revision": int(doc.revision),
            "content_hash": doc.content_sha256,
            "rel_path": doc.rel_path,
        }

    def _rel_path_for(self, canonical_id: str, manifest: Mapping[str, Any]) -> str:
        scope_type = str(manifest.get("governed_scope_type") or "project")
        project_id = str(manifest.get("project_id") or manifest.get("governed_scope_id") or "")
        owner = str(manifest.get("owner_user_id") or "team")
        bucket = (
            safe_path_segment(project_id, fallback="_unscoped")
            if scope_type == "project" and project_id
            else f"_private/{safe_path_segment(owner, fallback='owner')}"
        )
        title = str(
            manifest.get("canonical_name")
            or manifest.get("title")
            or manifest.get("design_object_key")
            or canonical_id
        )
        slug = safe_doc_slug(title, fallback="design")
        return f"{bucket}/{slug}__{canonical_id}.md"

    def _append_change_feed(self, entry: dict[str, Any]) -> int:
        with self._lock:
            feed = self.store.read_json(
                self._feed_path,
                {"high_watermark": 0, "events": []},
            )
            cursor = int(feed.get("high_watermark", 0) or 0) + 1
            events = list(feed.get("events", []))
            events.append({"cursor": cursor, **entry, "recorded_at": now_iso()})
            # Keep bounded recent history (last 2000 events)
            if len(events) > 2000:
                events = events[-2000:]
            self.store.write_json(
                self._feed_path,
                {"high_watermark": cursor, "events": events},
            )
            return cursor

    def feed_high_watermark(self) -> int:
        feed = self.store.read_json(
            self._feed_path,
            {"high_watermark": 0, "events": []},
        )
        return int(feed.get("high_watermark", 0) or 0)

    # ------------------------------------------------------------------
    # Compatibility surface for design_strategy / design_canonical / http_server
    # ------------------------------------------------------------------

    def get_manifest(self, canonical_resource_id: str) -> dict[str, Any] | None:
        if not canonical_resource_id or _SAFE_ID.fullmatch(canonical_resource_id) is None:
            return None
        doc = self.vault.get(canonical_resource_id)
        if doc is None:
            return None
        return self._doc_to_manifest(doc)

    def get_heads(self, canonical_resource_id: str) -> dict[str, Any]:
        doc = self.vault.get(canonical_resource_id)
        if doc is None:
            return {
                "canonical_resource_id": canonical_resource_id,
                "generation": 0,
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": {},
            }
        manifest = self._doc_to_manifest(doc)
        scope_ref = str(manifest.get("governed_scope_ref") or "")
        head_ref = {
            "canonical_revision": int(doc.revision),
            "canonical_content_hash": doc.content_sha256,
            "scope_ref": scope_ref,
            "state": "active",
            "acl_version": int(manifest.get("scope_acl_version") or 1),
            "scope_lifecycle_epoch": int(manifest.get("scope_lifecycle_epoch") or 1),
        }
        latest_shared = {f"grant_{scope_ref}": head_ref} if scope_ref else {}
        return {
            "canonical_resource_id": canonical_resource_id,
            "generation": int(doc.revision),
            "latest_owner": head_ref,
            "latest_owner_confirmed": head_ref,
            "latest_shared": latest_shared,
        }

    def get_revision_metadata(
        self,
        canonical_resource_id: str,
        canonical_revision: int,
    ) -> dict[str, Any] | None:
        doc = self.vault.get(canonical_resource_id)
        if doc is None or int(doc.revision) != int(canonical_revision):
            return None
        manifest = self._doc_to_manifest(doc)
        return {
            "canonical_resource_id": canonical_resource_id,
            "canonical_revision": int(doc.revision),
            "canonical_content_hash": doc.content_sha256,
            "revision_manifest_snapshot": manifest,
        }

    def commit_design_document(
        self,
        *,
        canonical_resource_id: str,
        manifest: Mapping[str, Any],
        content: str,
        expected_revision: int | None = None,
    ) -> VaultDocument:
        require_clean_canonical_text(
            {"title": manifest.get("title", ""), "summary": manifest.get("summary", ""), "content": content},
            error_prefix="design_text_quality_invalid",
        )
        cid = validate_doc_id(canonical_resource_id, field_name="canonical_resource_id")
        fm = dict(manifest)
        fm["schema_version"] = int(fm.get("schema_version") or DESIGN_VAULT_SCHEMA_VERSION)
        fm["id"] = cid
        fm["canonical_resource_id"] = cid
        fm["route_scope"] = "design_thinking"
        fm["resource_type"] = str(fm.get("resource_type") or "design_evolution")
        fm["lifecycle_status"] = str(fm.get("lifecycle_status") or "active")
        fm["lifecycle_epoch"] = int(fm.get("lifecycle_epoch") or 1)
        if isinstance(fm.get("artifact_members"), list):
            fm["artifact_members"] = _deduplicate_artifact_members(
                fm.get("artifact_members")
            )
        if not fm.get("project_id") and fm.get("governed_scope_id"):
            fm["project_id"] = str(fm["governed_scope_id"])
        rel_path = self._rel_path_for(cid, fm)
        doc = self.vault.put(
            doc_id=cid,
            rel_path=rel_path,
            frontmatter=fm,
            body=str(content or ""),
            expected_revision=expected_revision,
        )
        self._append_change_feed(
            {
                "route_scope": "design_thinking",
                "canonical_resource_id": cid,
                "canonical_revision": int(doc.revision),
                "canonical_content_hash": doc.content_sha256,
                "governed_scope_ref": str(fm.get("governed_scope_ref") or ""),
                "owner_user_id": str(fm.get("owner_user_id") or ""),
                "action": "upsert",
            }
        )
        return doc

    def candidate_manifests(
        self,
        principal: AuthenticatedPrincipal,
        proposal: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        self._require_principal(principal)
        authorized_scopes = self._authorized_scope_refs(principal, "read")
        authorized_projects = self._authorized_project_ids(principal, "read")
        proposal_scope = str(proposal.get("governed_scope_ref") or "")
        docs = self.vault.list_docs(include_body=False)
        candidates: list[dict[str, Any]] = []
        for meta in docs:
            if str(meta.get("lifecycle_status") or "active") != "active":
                continue
            if not self._can_access_manifest(
                principal, meta, authorized_scopes, authorized_projects
            ):
                continue
            if proposal_scope and str(meta.get("governed_scope_ref") or "") != proposal_scope:
                continue
            cid = str(meta.get("canonical_resource_id") or meta.get("id") or "")
            candidates.append(
                {
                    **meta,
                    "canonical_resource_id": cid,
                    "latest_canonical_revision": int(meta.get("revision", 1) or 1),
                    "latest_canonical_content_hash": str(meta.get("content_hash") or ""),
                }
            )
        return candidates

    def read(
        self,
        principal: AuthenticatedPrincipal,
        canonical_resource_id: str,
        *,
        requested_head: str = "",
        exact_revision: int | None = None,
        operation: str = "full_text",
        scope_ref: str = "",
        grant_id: str = "",
        start_line: int = 1,
        line_count: int = 80,
        query: str = "",
    ) -> dict[str, Any]:
        del requested_head
        self._require_principal(principal)
        if operation not in _READ_OPERATIONS:
            raise GeneratedAssetValidationError("generated_read_operation_invalid")
        doc = self.vault.get(canonical_resource_id)
        if doc is None:
            raise GeneratedAssetAuthorizationError("canonical_generated_asset_not_found")
        manifest = self._doc_to_manifest(doc)
        authorized_scopes = self._authorized_scope_refs(principal, "read")
        authorized_projects = self._authorized_project_ids(principal, "read")
        if not self._can_access_manifest(
            principal,
            manifest,
            authorized_scopes,
            authorized_projects,
            allow_archived=(manifest.get("owner_user_id") == principal.user_id),
        ):
            raise GeneratedAssetAuthorizationError("generated_read_forbidden")
        if exact_revision is not None and int(exact_revision) != int(doc.revision):
            raise GeneratedAssetConflictError("generated_exact_revision_stale")
        sliced = _slice_text_operation(
            doc.body,
            operation=operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
        )
        resolved_scope_ref = str(
            scope_ref or manifest.get("governed_scope_ref") or ""
        )
        shared = bool(resolved_scope_ref) and str(
            manifest.get("governed_scope_type") or "project"
        ) == "project"
        resolved_grant_id = str(
            grant_id or (f"grant_{resolved_scope_ref}" if shared else "")
        )
        return {
            "status": "readable_now",
            "canonical_resource_id": manifest["canonical_resource_id"],
            "canonical_revision": int(doc.revision),
            "resolved_revision": int(doc.revision),
            "content_hash": doc.content_sha256,
            "scope_ref": resolved_scope_ref,
            "grant_id": resolved_grant_id,
            "operation": operation,
            "manifest": manifest,
            **sliced,
        }

    def _to_resource_projection(
        self,
        principal: AuthenticatedPrincipal,
        meta: Mapping[str, Any],
    ) -> dict[str, Any]:
        cid = str(meta.get("canonical_resource_id") or meta.get("id") or "")
        scope_ref = str(meta.get("governed_scope_ref") or "")
        shared = bool(scope_ref) and str(meta.get("governed_scope_type") or "project") == "project"
        rev = int(meta.get("revision", 1) or 1)
        chash = str(meta.get("content_hash") or "")
        title = str(meta.get("title") or meta.get("canonical_name") or cid)
        summary = str(meta.get("summary") or meta.get("description") or "")
        caller = f"user:{principal.user_id}"
        grant_id = f"grant_{scope_ref}" if shared else ""
        exact_selector: dict[str, Any] = {
            "selector_version": "exact_resource_selector.v1",
            "plane": "generated",
            "resource_id": cid,
            "canonical_resource_id": cid,
            "canonical_revision": rev,
            "content_digest": chash,
            "scope_ref": scope_ref,
            "grant_id": grant_id,
        }
        deduped_members = _deduplicate_artifact_members(
            meta.get("artifact_members") or []
        )
        return {
            "resource_id": cid,
            "resource_type": str(meta.get("resource_type") or "design_evolution"),
            "title": title,
            "description": summary,
            "summary": summary,
            "owner_user_id": str(meta.get("owner_user_id") or ""),
            "space": "workspace" if shared else "personal",
            "workspace_id": "",
            "visibility": "workspace" if shared else "private",
            "exact_selector": exact_selector,
            "source": {
                "source_type": "canonical_generated_asset",
                "locator": "",
                "path_display": str(meta.get("rel_path") or ""),
                "repo_fingerprint": "",
                "relative_path": str(meta.get("rel_path") or ""),
                "owner_endpoint_id": "",
                "last_known_hash": chash,
                "metadata": {
                    "identity_kind": "canonical_generated_asset",
                    "canonical_resource_id": cid,
                    "canonical_revision": rev,
                    "exact_canonical_revision": rev,
                    "canonical_content_hash": chash,
                    "exact_canonical_content_hash": chash,
                    "requested_head": "latest_shared" if shared else "latest_owner",
                    "route_scope": "design_thinking",
                    "design_domain": str(meta.get("design_domain") or ""),
                    "object_kind": str(meta.get("object_kind") or ""),
                    "object_level": str(meta.get("object_level") or ""),
                    "standalone_value": str(meta.get("standalone_value") or ""),
                    "parent_object_key": str(meta.get("parent_object_key") or ""),
                    "design_object_key": str(meta.get("design_object_key") or ""),
                    "canonical_name": str(meta.get("canonical_name") or title),
                    "object_aliases": [str(x) for x in (meta.get("object_aliases") or [])],
                    "module_terms": [str(x) for x in (meta.get("module_terms") or [])],
                    "artifact_members": deduped_members,
                    "artifact_member_count": len(deduped_members),
                    "artifact_members_truncated": False,
                    "evolution_excerpt": str(meta.get("evolution_excerpt") or ""),
                    "governed_scope_ref": scope_ref,
                    "grant_id": grant_id,
                    "lifecycle_epoch": int(meta.get("lifecycle_epoch") or 1),
                    "does_not_expose_locator": True,
                },
            },
            "content_strategy": {
                "mode": "snapshot_authorized",
                "snapshot_policy": "exact_canonical_revision",
                "max_bytes": 262144,
                "allowed_load_modes": ["summary", "search", "line_range", "full_text"],
            },
            "access": {
                "discover": [caller],
                "read": [caller],
                "publish_state": "shared" if shared else "private",
                "permission_hint": "canonical_generated_exact_revision_required",
            },
            "content_index": {
                "summary": summary,
                "tags": [str(x) for x in (meta.get("tags") or [])],
                "intents": [str(x) for x in (meta.get("intents") or [])],
                "examples": [],
            },
            "quality": {"confidence": 1.0, "review_state": "canonical"},
            "status": "shared" if shared else "private",
            "created_at": str(meta.get("created_at") or now_iso()),
            "updated_at": str(meta.get("updated_at") or now_iso()),
        }

    def search_resources(
        self,
        principal: AuthenticatedPrincipal,
        *,
        query: str = "",
        scope: str = "all",
        limit: int = 10,
        route_scopes: Sequence[str] = ("design_thinking",),
        required_governed_scope_refs: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        del scope, route_scopes
        self._require_principal(principal)
        authorized_scopes = self._authorized_scope_refs(principal, "discover")
        authorized_projects = self._authorized_project_ids(principal, "discover")
        req_scopes = (
            {str(s).strip() for s in required_governed_scope_refs if str(s).strip()}
            if required_governed_scope_refs is not None
            else None
        )

        def _pred(meta: dict[str, Any]) -> bool:
            if not self._can_access_manifest(
                principal, meta, authorized_scopes, authorized_projects
            ):
                return False
            if req_scopes is not None:
                sr = str(meta.get("governed_scope_ref") or "")
                pid = str(meta.get("project_id") or meta.get("governed_scope_id") or "")
                if sr not in req_scopes and f"project:{pid}" not in req_scopes:
                    return False
            return True

        hits = self.vault.search(query, filter_fn=_pred, limit=max(1, min(100, int(limit or 10))))
        projected = [self._to_resource_projection(principal, item) for item in hits]
        for proj, raw in zip(projected, hits):
            proj["score"] = float(raw.get("score", 0.0) or 0.0)
            proj["hybrid_score"] = float(raw.get("hybrid_score", raw.get("search_score", 0.0)) or 0.0)
        doc_total = self.vault.count_docs()
        budget = max(256, doc_total)
        scanned = min(budget, len(projected))
        return {
            "status": "ok",
            "plane": "generated",
            "resources": projected,
            "items": projected,
            "count": len(projected),
            "candidate_scan_budget": budget,
            "candidate_scanned": scanned,
            "candidate_total_hint": scanned,
            "truncated": False,
            "index_kind": "markdown_vault_designs.v1",
            "catalog_version": f"designs_vault:{doc_total}",
            "permission_version": f"scopes:{len(authorized_scopes)}",
            "search_versions": [f"designs_vault:{doc_total}"],
        }

    def inspect_user_contributions(
        self,
        principal: AuthenticatedPrincipal,
        target_user_id: str,
        *,
        limit: int = 20,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        authorized_scopes = self._authorized_scope_refs(principal, "discover")
        authorized_projects = self._authorized_project_ids(principal, "discover")
        target = str(target_user_id or "").strip().casefold()

        def _pred(meta: dict[str, Any]) -> bool:
            if not self._can_access_manifest(
                principal, meta, authorized_scopes, authorized_projects
            ):
                return False
            return str(meta.get("owner_user_id") or "").strip().casefold() == target

        docs = self.vault.list_docs(filter_fn=_pred, include_body=False)
        cap = max(1, min(int(limit or 20), 100))
        projected = [self._to_resource_projection(principal, item) for item in docs[:cap]]
        doc_total = self.vault.count_docs()
        budget = max(256, doc_total)
        return {
            "status": "ok",
            "plane": "generated",
            "resources": projected,
            "count": len(projected),
            "candidate_scan_budget": budget,
            "candidate_scanned": min(budget, len(docs)),
            "truncated": len(docs) > cap,
            "index_kind": "markdown_vault_designs.v1",
            "catalog_version": f"designs_vault:{doc_total}",
        }

    def get_visible_resource(
        self,
        principal: AuthenticatedPrincipal,
        canonical_resource_id: str,
        *,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        self._require_principal(principal)
        doc = self.vault.get(canonical_resource_id)
        if doc is None:
            return None
        manifest = self._doc_to_manifest(doc)
        authorized_scopes = self._authorized_scope_refs(principal, "discover")
        authorized_projects = self._authorized_project_ids(principal, "discover")
        if not self._can_access_manifest(
            principal, manifest, authorized_scopes, authorized_projects
        ):
            return None
        if exact_selector is not None:
            try:
                validated = validate_exact_resource_selector(
                    exact_selector,
                    expected_resource_id=canonical_resource_id,
                )
            except (TypeError, ValueError):
                return None
            if validated.get("plane") != "generated":
                return None
        return self._to_resource_projection(principal, manifest)

    def resolve_exact_design_artifact_member(
        self,
        principal: AuthenticatedPrincipal,
        *,
        parent_exact_selector: Mapping[str, Any],
        member_canonical_view_id: str,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        validated = validate_exact_resource_selector(
            parent_exact_selector,
            expected_resource_id=str(parent_exact_selector.get("resource_id", "")),
        )
        cid = str(validated["canonical_resource_id"])
        doc = self.vault.get(cid)
        if doc is None:
            raise GeneratedAssetAuthorizationError("design_member_parent_not_available")
        manifest = self._doc_to_manifest(doc)
        authorized_scopes = self._authorized_scope_refs(principal, "read")
        authorized_projects = self._authorized_project_ids(principal, "read")
        if not self._can_access_manifest(
            principal, manifest, authorized_scopes, authorized_projects
        ):
            raise GeneratedAssetAuthorizationError("design_member_parent_permission_required")
        if int(validated["canonical_revision"]) != int(doc.revision) or str(
            validated["content_digest"]
        ) != doc.content_sha256:
            raise GeneratedAssetConflictError("design_member_parent_selector_stale")
        members = _deduplicate_artifact_members(manifest.get("artifact_members") or [])
        matched = next(
            (
                m
                for m in reversed(members)
                if str(m.get("canonical_view_id") or "") == member_canonical_view_id
                or str(dict(m.get("artifact_ref") or {}).get("artifact_view_id") or "")
                == member_canonical_view_id
            ),
            None,
        )
        if matched is None:
            raise GeneratedAssetAuthorizationError("design_member_not_found_in_parent")
        ref = dict(matched.get("artifact_ref") or {})
        normalized_member = {
            **matched,
            "canonical_resource_id": str(
                matched.get("canonical_resource_id") or ref.get("artifact_id") or ""
            ),
            "canonical_view_id": str(
                matched.get("canonical_view_id") or ref.get("artifact_view_id") or ""
            ),
        }
        return {
            "parent": manifest,
            "member": normalized_member,
        }

    def list_generated_route_assets(
        self,
        principal: AuthenticatedPrincipal,
        *,
        route_scope: str = "design_thinking",
        resource_type: str = "",
        governed_scope_ref: str = "",
        cursor: int = 0,
        limit: int = 100,
        catalog_snapshot_id: str = "",
        owner_sync_only: bool = False,
    ) -> dict[str, Any]:
        del resource_type, catalog_snapshot_id, owner_sync_only
        self._require_principal(principal)
        if route_scope != "design_thinking":
            return {"status": "ok", "entries": [], "next_cursor": 0, "has_more": False}
        authorized_scopes = self._authorized_scope_refs(principal, "discover")
        authorized_projects = self._authorized_project_ids(principal, "discover")
        docs = self.vault.list_docs(include_body=False)
        entries: list[dict[str, Any]] = []
        for meta in docs:
            if not self._can_access_manifest(
                principal, meta, authorized_scopes, authorized_projects
            ):
                continue
            if governed_scope_ref and str(meta.get("governed_scope_ref") or "") != governed_scope_ref:
                continue
            cid = str(meta.get("canonical_resource_id") or meta.get("id") or "")
            entries.append(
                {
                    **meta,
                    "canonical_resource_id": cid,
                    "latest_canonical_revision": int(meta.get("revision", 1) or 1),
                    "latest_canonical_content_hash": str(meta.get("content_hash") or ""),
                }
            )
        offset = max(0, int(cursor or 0))
        page_size = max(1, min(200, int(limit or 100)))
        sliced = entries[offset : offset + page_size]
        has_more = offset + page_size < len(entries)
        return {
            "status": "ok",
            "route_scope": route_scope,
            "entries": sliced,
            "next_cursor": offset + len(sliced) if has_more else 0,
            "has_more": has_more,
            "high_watermark": len(entries),
        }

    def read_change_feed(
        self,
        principal: AuthenticatedPrincipal,
        *,
        route_scope: str = "design_thinking",
        cursor: int = 0,
        limit: int = 200,
        owner_sync_only: bool = False,
    ) -> dict[str, Any]:
        del owner_sync_only
        self._require_principal(principal)
        if route_scope != "design_thinking":
            return {"status": "ok", "events": [], "next_cursor": cursor, "high_watermark": cursor}
        feed = self.store.read_json(self._feed_path, {"high_watermark": 0, "events": []})
        authorized_scopes = self._authorized_scope_refs(principal, "discover")
        events = []
        for ev in feed.get("events", []):
            ev_cursor = int(ev.get("cursor", 0) or 0)
            if ev_cursor <= int(cursor or 0):
                continue
            sr = str(ev.get("governed_scope_ref") or "")
            if (
                str(ev.get("owner_user_id") or "") == principal.user_id
                or (sr and sr in authorized_scopes)
            ):
                events.append(ev)
                if len(events) >= max(1, min(200, int(limit or 200))):
                    break
        next_cursor = int(events[-1]["cursor"]) if events else int(cursor or 0)
        return {
            "status": "ok",
            "events": events,
            "next_cursor": next_cursor,
            "high_watermark": int(feed.get("high_watermark", 0) or 0),
        }

    def list_open_reviews(
        self,
        principal: AuthenticatedPrincipal,
        route_scope: str = "design_thinking",
        *,
        cursor: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        del cursor
        self._require_principal(principal)
        items: list[dict[str, Any]] = []
        if self._reviews_root.is_dir():
            for path in sorted(self._reviews_root.glob("*.json"))[: max(1, int(limit or 100))]:
                try:
                    item = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if item.get("route_scope") == route_scope and item.get("status") == "open":
                    items.append(item)
        return {"status": "ok", "reviews": items, "count": len(items)}

    # ------------------------------------------------------------------
    # Direct clean /designs/* API (MD-First human & desktop operations)
    # ------------------------------------------------------------------

    def list_designs(
        self,
        principal: AuthenticatedPrincipal,
        *,
        project_id: str = "",
        domain: str = "",
        include_archived: bool = False,
        include_body: bool = False,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        authorized_scopes = self._authorized_scope_refs(principal, "read")
        authorized_projects = self._authorized_project_ids(principal, "read")
        target_proj = str(project_id or "").strip()
        target_domain = str(domain or "").strip().casefold()

        def _pred(meta: dict[str, Any]) -> bool:
            if not self._can_access_manifest(
                principal,
                meta,
                authorized_scopes,
                authorized_projects,
                allow_archived=include_archived,
            ):
                return False
            if target_proj and str(meta.get("project_id") or meta.get("governed_scope_id") or "") != target_proj:
                return False
            if target_domain and str(meta.get("design_domain") or "").casefold() != target_domain:
                return False
            return True

        items = self.vault.list_docs(filter_fn=_pred, include_body=include_body)
        return {"status": "ok", "count": len(items), "designs": items}

    def _save_revision_snapshot(
        self,
        doc: VaultDocument,
        *,
        max_snapshots: int = 5,
    ) -> str:
        """Persist a lightweight pre-mutation snapshot under ``designs/.history/<id>/``."""

        try:
            doc_dir = (
                self.vault.root
                / ".history"
                / safe_path_segment(doc.doc_id, fallback="design")
            )
            doc_dir.mkdir(parents=True, exist_ok=True)
            snap_name = f"rev_{int(doc.revision):04d}.md"
            snap_path = doc_dir / snap_name
            rendered = render_markdown_document(doc.frontmatter, doc.body)
            atomic_write_bytes(snap_path, rendered.encode("utf-8"))
            existing_snaps = sorted(doc_dir.glob("rev_*.md"))
            if len(existing_snaps) > max_snapshots:
                for stale in existing_snaps[:-max_snapshots]:
                    try:
                        stale.unlink()
                    except OSError:
                        pass
            return snap_path.relative_to(self.vault.root).as_posix()
        except OSError:
            return ""

    def list_revision_snapshots(self, design_id: str) -> list[str]:
        clean = safe_path_segment(str(design_id or "").strip(), fallback="design")
        doc_dir = self.vault.root / ".history" / clean
        if not doc_dir.is_dir():
            return []
        return [p.name for p in sorted(doc_dir.glob("rev_*.md"))]

    def upsert_design_by_member(
        self,
        principal: AuthenticatedPrincipal,
        *,
        design_id: str = "",
        manifest: Mapping[str, Any],
        content: str,
        expected_revision: int | None = None,
    ) -> VaultDocument:
        """Project-authorized collaborative create/update with history snapshot & contributor tracking."""

        self._require_principal(principal)
        cid = (
            validate_doc_id(design_id, field_name="design_id")
            if str(design_id or "").strip()
            else self.allocate_canonical_resource_id()
        )
        authorized_scopes = self._authorized_scope_refs(principal, "read")
        authorized_projects = self._authorized_project_ids(principal, "read")
        existing = self.vault.get(cid)
        if existing is not None:
            existing_manifest = self._doc_to_manifest(existing)
            if not self._can_access_manifest(
                principal, existing_manifest, authorized_scopes, authorized_projects, allow_archived=True
            ):
                raise GeneratedAssetAuthorizationError("design_action_forbidden")
            self._save_revision_snapshot(existing)
            fm = {**existing.frontmatter, **dict(manifest)}
            # Preserve original creator
            fm["owner_user_id"] = str(existing.frontmatter.get("owner_user_id") or principal.user_id)
        else:
            fm = dict(manifest)
            target_proj = str(fm.get("project_id") or "").strip()
            if target_proj and authorized_projects and target_proj not in authorized_projects:
                raise GeneratedAssetAuthorizationError("design_project_forbidden")
            if target_proj:
                fm.setdefault("governed_scope_type", "project")
                fm.setdefault("governed_scope_id", target_proj)
                if not str(fm.get("governed_scope_ref") or "").strip():
                    for item in self._authorized_scope_items(principal, "read"):
                        st = str(item.get("scope_type") or "") if isinstance(item, Mapping) else str(getattr(item, "scope_type", "") or "")
                        pid = str(item.get("subject_id") or item.get("scope_id") or "") if isinstance(item, Mapping) else str(getattr(item, "subject_id", "") or getattr(item, "scope_id", "") or "")
                        sref = str(item.get("scope_ref") or "") if isinstance(item, Mapping) else str(getattr(item, "scope_ref", "") or "")
                        if st == "project" and pid == target_proj and sref:
                            fm["governed_scope_ref"] = sref
                            break
            fm.setdefault("owner_user_id", principal.user_id)

        contributors = [
            str(u).strip()
            for u in (fm.get("contributors") or [])
            if str(u).strip()
        ]
        owner_uid = str(fm.get("owner_user_id") or "").strip()
        if owner_uid and owner_uid not in contributors:
            contributors.insert(0, owner_uid)
        if principal.user_id not in contributors:
            contributors.append(principal.user_id)
        fm["contributors"] = contributors
        fm["last_edited_by"] = principal.user_id
        if manifest.get("summary") is not None and manifest.get("description") is None:
            fm["description"] = str(fm.get("summary") or "")
        elif manifest.get("description") is not None and manifest.get("summary") is None:
            fm["summary"] = str(fm.get("description") or "")
        return self.commit_design_document(
            canonical_resource_id=cid,
            manifest=fm,
            content=content,
            expected_revision=expected_revision,
        )

    def apply_design_action(
        self,
        principal: AuthenticatedPrincipal,
        design_id: str,
        action: str,
        *,
        updates: Mapping[str, Any] | None = None,
        expected_revision: int | None = None,
        is_maintainer_or_admin: bool = False,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        doc = self.vault.get(design_id)
        if doc is None:
            raise VaultNotFoundError(f"design_not_found:{design_id}")
        manifest = self._doc_to_manifest(doc)
        authorized_scopes = self._authorized_scope_refs(principal, "read")
        authorized_projects = self._authorized_project_ids(principal, "read")
        if not self._can_access_manifest(
            principal, manifest, authorized_scopes, authorized_projects, allow_archived=True
        ):
            raise GeneratedAssetAuthorizationError("design_action_forbidden")

        op = str(action or "").strip().casefold()
        owner_uid = str(doc.frontmatter.get("owner_user_id") or "").strip()
        is_owner = (not owner_uid) or (owner_uid == principal.user_id)
        previous_revision = int(doc.revision)

        if op == "delete":
            if not is_owner and not is_maintainer_or_admin:
                raise GeneratedAssetAuthorizationError("design_delete_owner_or_maintainer_required")
            snapshot_rel = self._save_revision_snapshot(doc)
            deleted = self.vault.delete(design_id)
            return {
                "status": "ok",
                "action": "deleted",
                "design_id": design_id,
                "deleted": deleted,
                "previous_revision": previous_revision,
                "snapshot": snapshot_rel,
            }

        fm = dict(doc.frontmatter)
        body = doc.body
        patch = dict(updates or {})
        if op == "archive":
            fm["lifecycle_status"] = "archived"
            fm["archived_by"] = principal.user_id
        elif op in {"restore", "unarchive"}:
            fm["lifecycle_status"] = "active"
            fm.pop("archived_by", None)
        elif op == "edit":
            for key in ("title", "summary", "description", "design_domain", "tags", "intents", "module_terms"):
                if key in patch and patch[key] is not None:
                    fm[key] = patch[key]
            if patch.get("summary") is not None and patch.get("description") is None:
                fm["description"] = str(fm.get("summary") or "")
            elif patch.get("description") is not None and patch.get("summary") is None:
                fm["summary"] = str(fm.get("description") or "")
            if "body" in patch or "content" in patch:
                body = str(patch.get("body") if "body" in patch else patch.get("content") or "")
        elif op == "append":
            addition = str(
                patch.get("body")
                if patch.get("body") is not None
                else patch.get("content")
                if patch.get("content") is not None
                else patch.get("text")
                or ""
            ).strip()
            if not addition:
                raise ValueError("design_append_content_required")
            body = f"{body.rstrip()}\n\n{addition}" if body.strip() else addition
            if patch.get("summary"):
                fm["summary"] = str(patch["summary"]).strip()
                if patch.get("description") is None:
                    fm["description"] = fm["summary"]
            elif patch.get("description"):
                fm["description"] = str(patch["description"]).strip()
                fm["summary"] = fm["description"]
            if patch.get("title"):
                fm["title"] = str(patch["title"]).strip()
            for list_key in ("tags", "intents", "module_terms"):
                if isinstance(patch.get(list_key), list):
                    existing_vals = [str(v).strip() for v in (fm.get(list_key) or []) if str(v).strip()]
                    new_vals = [str(v).strip() for v in patch[list_key] if str(v).strip()]
                    fm[list_key] = list(dict.fromkeys([*existing_vals, *new_vals]))
        else:
            raise ValueError(f"design_action_invalid:{op}")

        # Save previous revision snapshot & track collaborative contributors
        snapshot_rel = self._save_revision_snapshot(doc)
        contributors = [str(u).strip() for u in (fm.get("contributors") or []) if str(u).strip()]
        if owner_uid and owner_uid not in contributors:
            contributors.insert(0, owner_uid)
        if principal.user_id not in contributors:
            contributors.append(principal.user_id)
        fm["contributors"] = contributors
        fm["last_edited_by"] = principal.user_id

        updated = self.commit_design_document(
            canonical_resource_id=design_id,
            manifest=fm,
            content=body,
            expected_revision=expected_revision,
        )
        return {
            "status": "ok",
            "action": op,
            "previous_revision": previous_revision,
            "snapshot": snapshot_rel,
            "design": updated.as_dict(include_body=True),
        }

    def storage_status(self, route_scopes: Sequence[str] = ("design_thinking",)) -> dict[str, Any]:
        del route_scopes
        stats = self.vault.stats()
        pending = (
            sum(1 for _ in self._pending_root.glob("*.json"))
            if self._pending_root.is_dir()
            else 0
        )
        return {
            "plane": "designs",
            "authority": "markdown_vault",
            "root": stats["root"],
            "routes": {
                "design_thinking": {
                    "canonical_resources": stats["doc_count"],
                    "pending_proposals": pending,
                }
            },
        }

    def stats(self) -> dict[str, Any]:
        return self.vault.stats()

    def reindex(self) -> dict[str, Any]:
        return self.vault.reindex()

    def reset(self, *, project_id: str | None = None) -> dict[str, Any]:
        result = self.vault.reset(project_id=project_id)
        if not project_id:
            # Also clear pending proposal queue when resetting entire designs plane
            for folder in (self._pending_root, self._receipts_root, self._reviews_root):
                if folder.is_dir():
                    for p in folder.glob("*.json"):
                        p.unlink(missing_ok=True)
            self._feed_path.unlink(missing_ok=True)
        return result


class DesignProposalEngine:
    """Lightweight file-backed queue driving ``DesignGeneratedRouteStrategy`` into ``MarkdownVault``."""

    def __init__(self, repository: CentralDesignVaultRepository) -> None:
        self.repository = repository
        self.strategies: dict[str, GeneratedRouteStrategy] = {}
        self._lock = threading.RLock()

    def register_strategy(self, strategy: GeneratedRouteStrategy) -> None:
        self.strategies[str(strategy.route_scope)] = strategy

    def _pending_path(self, proposal_id: str) -> Path:
        return self.repository._pending_root / f"{safe_path_segment(proposal_id)}.json"

    def _receipt_path(self, proposal_id: str) -> Path:
        return self.repository._receipts_root / f"{safe_path_segment(proposal_id)}.json"

    def submit(
        self,
        principal: AuthenticatedPrincipal,
        proposal: Mapping[str, Any],
    ) -> dict[str, Any]:
        route_scope = str(proposal.get("route_scope") or "")
        strategy = self.strategies.get(route_scope)
        if strategy is None:
            raise GeneratedAssetValidationError(f"unsupported_generated_route:{route_scope}")
        strategy.validate_proposal(proposal, principal)
        proposal_id = validate_doc_id(
            str(proposal.get("proposal_id") or ""), field_name="proposal_id"
        )
        payload_hash = str(proposal.get("proposal_payload_hash") or "")
        with self._lock:
            rpath = self._receipt_path(proposal_id)
            if rpath.is_file():
                existing_receipt = _complete_receipt(
                    json.loads(rpath.read_text(encoding="utf-8")),
                    proposal,
                )
                return {
                    "status": existing_receipt.get("outcome", "completed"),
                    "proposal_id": proposal_id,
                    "proposal_payload_hash": payload_hash,
                    "terminal_receipt": existing_receipt,
                }
            ppath = self._pending_path(proposal_id)
            if not ppath.is_file():
                record = {
                    "proposal_id": proposal_id,
                    "proposal_payload_hash": payload_hash,
                    "route_scope": route_scope,
                    "state": "queued",
                    "principal": {
                        "user_id": principal.user_id,
                        "endpoint_id": principal.endpoint_id,
                        "team_id": principal.team_id,
                        "roles": list(principal.roles),
                    },
                    "proposal": _json_clone(proposal),
                    "attempts": 0,
                    "lease_owner": "",
                    "lease_expires_at": 0.0,
                    "next_retry_at": 0.0,
                    "submitted_at": now_iso(),
                    "updated_at": now_iso(),
                }
                atomic_write_bytes(ppath, json.dumps(record, ensure_ascii=False).encode("utf-8"))
            return {
                "status": "proposal_submitted",
                "proposal_id": proposal_id,
                "proposal_payload_hash": payload_hash,
            }

    def get_status(
        self,
        principal: AuthenticatedPrincipal,
        *,
        route_scope: str,
        proposal_id: str,
        proposal_payload_hash: str = "",
    ) -> dict[str, Any] | None:
        del principal, route_scope, proposal_payload_hash
        rpath = self._receipt_path(proposal_id)
        if rpath.is_file():
            receipt = _complete_receipt(json.loads(rpath.read_text(encoding="utf-8")))
            return {
                "status": receipt.get("outcome", "completed"),
                "proposal_id": proposal_id,
                "terminal_receipt": receipt,
            }
        ppath = self._pending_path(proposal_id)
        if ppath.is_file():
            record = json.loads(ppath.read_text(encoding="utf-8"))
            return {
                "status": record.get("state", "queued"),
                "proposal_id": proposal_id,
                "attempts": int(record.get("attempts", 0) or 0),
                "last_error": str(record.get("last_error") or ""),
            }
        return None

    def get_receipt(
        self,
        principal: AuthenticatedPrincipal,
        *,
        proposal_id: str,
        proposal_payload_hash: str = "",
    ) -> dict[str, Any] | None:
        del principal, proposal_payload_hash
        rpath = self._receipt_path(proposal_id)
        if not rpath.is_file():
            return None
        return _complete_receipt(json.loads(rpath.read_text(encoding="utf-8")))

    def claim(
        self,
        route_scope: str,
        worker_id: str,
        *,
        limit: int = 1,
        lease_seconds: int = 300,
    ) -> list[dict[str, Any]]:
        now = time.time()
        claimed: list[dict[str, Any]] = []
        with self._lock:
            for ppath in sorted(self.repository._pending_root.glob("*.json")):
                if len(claimed) >= max(1, int(limit or 1)):
                    break
                try:
                    record = json.loads(ppath.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if record.get("route_scope") != route_scope:
                    continue
                state = str(record.get("state") or "queued")
                if state not in {"queued", "retryable", "leased"}:
                    continue
                if state == "leased" and float(record.get("lease_expires_at", 0.0) or 0.0) > now:
                    continue
                if float(record.get("next_retry_at", 0.0) or 0.0) > now:
                    continue
                record["state"] = "leased"
                record["lease_owner"] = worker_id
                record["lease_expires_at"] = now + max(30, int(lease_seconds or 300))
                record["attempts"] = int(record.get("attempts", 0) or 0) + 1
                record["updated_at"] = now_iso()
                atomic_write_bytes(ppath, json.dumps(record, ensure_ascii=False).encode("utf-8"))
                claimed.append(record)
        return claimed

    def process(self, record: Mapping[str, Any]) -> dict[str, Any]:
        route_scope = str(record.get("route_scope") or "")
        strategy = self.strategies.get(route_scope)
        if strategy is None:
            raise GeneratedAssetValidationError(f"unsupported_generated_route:{route_scope}")
        proposal = dict(record["proposal"])
        pinfo = dict(record["principal"])
        principal = AuthenticatedPrincipal(
            user_id=str(pinfo.get("user_id") or ""),
            endpoint_id=str(pinfo.get("endpoint_id") or ""),
            team_id=str(pinfo.get("team_id") or "default"),
            roles=tuple(pinfo.get("roles") or ()),
        )
        candidate_ids = strategy.candidate_ids(self.repository, proposal, principal)
        candidates: list[dict[str, Any]] = []
        for cid in candidate_ids:
            m = self.repository.get_manifest(cid)
            if m is not None:
                candidates.append(m)
        current_id = str(proposal.get("canonical_resource_id") or "")
        current = self.repository.get_manifest(current_id) if current_id else None

        raw_decision = strategy.decide(proposal, current, candidates, principal)
        decision = (
            raw_decision
            if isinstance(raw_decision, GeneratedRouteDecision)
            else GeneratedRouteDecision(**dict(raw_decision))
        )

        proposal_id = str(proposal["proposal_id"])
        payload_hash = str(proposal.get("proposal_payload_hash") or "")
        accepted_cid = ""
        accepted_rev = 0
        accepted_hash = ""
        outcome = "completed"
        binding_action = "bound"

        if decision.engine_action == "create_revision":
            target_cid = (
                decision.canonical_resource_id
                or self.repository.allocate_canonical_resource_id()
            )
            merged_manifest = {
                **dict(dict(proposal.get("route_payload") or {}).get("manifest") or {}),
                **dict(decision.manifest or {}),
                "owner_user_id": principal.user_id,
                "governed_scope_ref": str(proposal.get("governed_scope_ref") or ""),
                "scope_acl_version": int(proposal.get("expected_acl_version", 1) or 1),
                "scope_lifecycle_epoch": int(
                    proposal.get("observed_scope_lifecycle_epoch", 1) or 1
                ),
            }
            doc = self.repository.commit_design_document(
                canonical_resource_id=target_cid,
                manifest=merged_manifest,
                content=decision.content or str(proposal.get("proposed_content_body") or ""),
            )
            accepted_cid = doc.doc_id
            accepted_rev = int(doc.revision)
            accepted_hash = doc.content_sha256
        elif decision.engine_action in {"bind_existing", "noop"}:
            target_cid = decision.canonical_resource_id or current_id
            existing_doc = self.repository.vault.get(target_cid) if target_cid else None
            if existing_doc is not None:
                accepted_cid = existing_doc.doc_id
                accepted_rev = int(existing_doc.revision)
                accepted_hash = existing_doc.content_sha256
        else:
            outcome = "review_required"
            binding_action = "conflict"

        receipt = _complete_receipt(
            {
                "proposal_id": proposal_id,
                "proposal_payload_hash": payload_hash,
                "route_scope": route_scope,
                "owner_user_id": principal.user_id,
                "origin_endpoint_id": str(proposal.get("origin_endpoint_id") or ""),
                "local_resource_id": str(proposal.get("local_resource_id") or ""),
                "local_revision": int(proposal.get("local_revision", 1) or 1),
                "local_content_hash": str(proposal.get("local_content_hash") or ""),
                "outcome": outcome,
                "engine_action": decision.engine_action,
                "route_decision_code": decision.route_decision_code,
                "binding_action": binding_action,
                "canonical_resource_id": accepted_cid,
                "accepted_canonical_revision": accepted_rev,
                "accepted_canonical_content_hash": accepted_hash,
                "input_base_revision": int(proposal.get("base_canonical_revision", 0) or 0),
                "input_base_content_hash": str(
                    proposal.get("base_canonical_content_hash") or ""
                ),
                "actual_committed_parent": int(accepted_rev),
                "reason": decision.reason,
                "receipt_cursor": int(time.time_ns() // 1000),
                "completed_at": now_iso(),
            },
            proposal,
        )
        with self._lock:
            atomic_write_bytes(
                self._receipt_path(proposal_id),
                json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            self._pending_path(proposal_id).unlink(missing_ok=True)
        strategy.finalize_commit(proposal, receipt, principal)
        return receipt

    def mark_retryable(self, proposal_id: str, reason: str, *, delay_seconds: int = 30) -> None:
        with self._lock:
            ppath = self._pending_path(proposal_id)
            if not ppath.is_file():
                return
            record = json.loads(ppath.read_text(encoding="utf-8"))
            record["state"] = "retryable"
            record["last_error"] = str(reason or "")[:400]
            record["lease_owner"] = ""
            record["lease_expires_at"] = 0.0
            record["next_retry_at"] = time.time() + max(5, int(delay_seconds))
            record["updated_at"] = now_iso()
            atomic_write_bytes(ppath, json.dumps(record, ensure_ascii=False).encode("utf-8"))

    def mark_failed(self, proposal_id: str, reason: str) -> None:
        with self._lock:
            ppath = self._pending_path(proposal_id)
            if not ppath.is_file():
                return
            record = json.loads(ppath.read_text(encoding="utf-8"))
            receipt = _complete_receipt(
                {
                    "proposal_id": proposal_id,
                    "proposal_payload_hash": str(record.get("proposal_payload_hash") or ""),
                    "route_scope": str(record.get("route_scope") or "design_thinking"),
                    "outcome": "rejected",
                    "engine_action": "no_commit",
                    "route_decision_code": "central_failed",
                    "binding_action": "unchanged",
                    "reason": str(reason or "failed")[:400],
                    "receipt_cursor": int(time.time_ns() // 1000),
                    "completed_at": now_iso(),
                },
                record.get("proposal") if isinstance(record.get("proposal"), Mapping) else None,
            )
            atomic_write_bytes(
                self._receipt_path(proposal_id),
                json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            ppath.unlink(missing_ok=True)

    def release_quota_deferred(self, route_scope: str) -> int:
        del route_scope
        return 0

    def resolve_review(self, principal: AuthenticatedPrincipal, command: Mapping[str, Any]) -> dict[str, Any]:
        del principal, command
        return {"status": "ok"}


__all__ = [
    "CentralDesignVaultRepository",
    "DesignProposalEngine",
    "GeneratedAssetAuthorizationError",
    "GeneratedAssetConflictError",
    "GeneratedAssetTextQualityError",
    "GeneratedAssetValidationError",
    "GeneratedCatalogGapError",
    "GeneratedDecisionStaleError",
    "GeneratedRouteDecision",
    "GeneratedRouteStrategy",
]
