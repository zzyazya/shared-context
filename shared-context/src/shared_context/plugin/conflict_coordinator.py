from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
import os
from pathlib import Path
import time
from typing import Any, Mapping, Sequence, TYPE_CHECKING

from ..contracts.config import (
    broker_token,
    broker_url,
    load_runtime_config,
    owner_endpoint_token,
    owner_endpoint_url,
)
from ..contracts.conflict_review import (
    CONFLICT_EXCHANGE_MODES,
    CONFLICT_GRANT_TTL_SECONDS,
    CONFLICT_MAX_AUTO_PEERS,
    CONFLICT_REVIEW_NOTIFICATION_EVENT,
    CONFLICT_REVIEW_RESULT_EVENT,
    CONFLICT_REVIEW_TRIGGER_MODES,
    CONFLICT_REVIEW_TTL_DAYS,
    INTERNAL_CONFLICT_REVIEW_ENV,
    build_conflict_ai_review_prompt,
    canonical_path_key,
    is_excel_config_path,
    normalize_rel_path,
    recommended_exchange_mode,
    validate_conflict_review_id,
)
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.utils import now_iso, sha256_text
from .git_wip_scanner import (
    build_bundled_git_diff_patch,
    check_remote_drift,
    discover_git_repo_info,
    probe_patch_merge_conflicts,
    scan_git_wip,
)

if TYPE_CHECKING:
    from .sidecar import LocalSidecar

LOCAL_CONFLICT_SCHEMA_VERSION = "conflict_local.v1"
HEARTBEAT_INTERVAL_SECONDS = 180.0
TOUCHED_FILE_TTL_SECONDS = 7 * 86400.0
CONFLICT_TRIGGER_MODE_ENV = "SHARED_CONTEXT_CONFLICT_REVIEW_TRIGGER"
CONFLICT_MAX_AUTO_PEERS_ENV = "SHARED_CONTEXT_CONFLICT_MAX_AUTO_PEERS"

_LOCAL_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS conflict_local_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_touched_files (
        repo_key TEXT NOT NULL,
        path_key TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        touched_at_epoch REAL NOT NULL,
        PRIMARY KEY (repo_key, path_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conflict_grants (
        requester_user_id TEXT NOT NULL,
        repo_key TEXT NOT NULL,
        path_key TEXT NOT NULL,
        mode TEXT NOT NULL,
        expires_at_epoch REAL NOT NULL,
        PRIMARY KEY (requester_user_id, repo_key, path_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS synced_repo_state (
        repo_key TEXT PRIMARY KEY,
        repo_root TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        snapshot_hash TEXT NOT NULL,
        index_mtime REAL NOT NULL,
        head_mtime REAL NOT NULL,
        file_count INTEGER NOT NULL,
        last_synced_epoch REAL NOT NULL,
        last_heartbeat_epoch REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS local_review_cache (
        review_id TEXT PRIMARY KEY,
        repo_key TEXT NOT NULL,
        repo_root TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        result_json TEXT NOT NULL,
        updated_at_epoch REAL NOT NULL,
        expires_at_epoch REAL NOT NULL
    )
    """,
)


def is_internal_conflict_review_env(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    raw = str(source.get(INTERNAL_CONFLICT_REVIEW_ENV, "")).strip().casefold()
    return raw in {"1", "true", "yes", "on"}


def conflict_review_trigger_mode() -> str:
    raw = str(os.environ.get(CONFLICT_TRIGGER_MODE_ENV, "auto")).strip().casefold()
    return raw if raw in CONFLICT_REVIEW_TRIGGER_MODES else "auto"


def conflict_max_auto_peers() -> int:
    raw = str(os.environ.get(CONFLICT_MAX_AUTO_PEERS_ENV, str(CONFLICT_MAX_AUTO_PEERS))).strip()
    try:
        return max(1, min(20, int(raw)))
    except ValueError:
        return CONFLICT_MAX_AUTO_PEERS


class ConflictReviewCoordinator:
    """Sidecar orchestrator for Git WIP presence, file-level conflict check, and multi-peer pre-review."""

    def __init__(self, sidecar: LocalSidecar) -> None:
        self.sidecar = sidecar
        self.paths = sidecar.paths
        self.db_path = self.paths.runtime / "conflicts" / "conflict-local.sqlite3"
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=_LOCAL_SCHEMA_STATEMENTS,
            meta_table="conflict_local_meta",
            schema_version=LOCAL_CONFLICT_SCHEMA_VERSION,
            reset_required_error="conflict_local_schema_reset_required",
        )

    def _purge_local_expired(self, db: Any, now: float) -> None:
        db.execute(
            "DELETE FROM agent_touched_files WHERE touched_at_epoch <= ?",
            (now - TOUCHED_FILE_TTL_SECONDS,),
        )
        db.execute(
            "DELETE FROM conflict_grants WHERE expires_at_epoch <= ?",
            (now,),
        )
        db.execute(
            "DELETE FROM local_review_cache WHERE expires_at_epoch <= ?",
            (now,),
        )

    def _ensure_broker_principal(self) -> tuple[bool, str]:
        identity = self.sidecar.state.get_identity()
        policies = self.sidecar.state.get_policies()
        if identity is None:
            return False, "identity_required"
        if not policies.route_enabled or not policies.team_broker_enabled:
            return False, "team_broker_disabled"
        # Handle the case where Sidecar started before config.json was written/updated.
        if not getattr(self.sidecar.team, "base_url", ""):
            cfg = load_runtime_config(self.paths)
            central_url = broker_url(cfg)
            if central_url:
                from .central_client import HttpTeamBrokerClient

                self.sidecar.runtime_config = cfg
                self.sidecar.team = HttpTeamBrokerClient(central_url, broker_token(cfg))
                self.sidecar.owner_endpoint_url = owner_endpoint_url(cfg, central_url)
                self.sidecar.owner_endpoint_token = owner_endpoint_token(cfg)
                self.sidecar.refresh_identity_binding()
        ensure_fn = getattr(self.sidecar, "_ensure_central_endpoint_principal", None)
        if callable(ensure_fn):
            try:
                ensure_fn(identity)
            except Exception as exc:
                return False, f"central_principal_failed:{exc}"
        return True, ""

    def record_agent_touched_files(
        self,
        workspace_path: str | Path,
        files: Sequence[str],
        *,
        now_epoch: float | None = None,
    ) -> int:
        """Record files explicitly modified by an AI agent for high-confidence provenance."""
        info = discover_git_repo_info(Path(workspace_path))
        if info is None:
            return 0
        repo_root = Path(info["repo_root"]).resolve()
        repo_key = str(info["repo_key"])
        now = time.time() if now_epoch is None else float(now_epoch)
        rows: list[tuple[str, str, str, float]] = []
        for raw_file in files:
            raw_str = str(raw_file or "").strip()
            if not raw_str:
                continue
            candidate = Path(raw_str)
            if candidate.is_absolute():
                try:
                    rel = normalize_rel_path(str(candidate.resolve().relative_to(repo_root)))
                except ValueError:
                    continue
            else:
                rel = normalize_rel_path(raw_str)
            if not rel:
                continue
            rows.append((repo_key, canonical_path_key(rel), rel, now))
        if not rows:
            return 0
        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_local_expired(db, now)
            db.executemany(
                """
                INSERT OR REPLACE INTO agent_touched_files(repo_key, path_key, rel_path, touched_at_epoch)
                VALUES (?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    def _agent_touched_map(self, repo_key: str, *, now: float) -> dict[str, float]:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """
                SELECT rel_path, touched_at_epoch
                FROM agent_touched_files
                WHERE repo_key=? AND touched_at_epoch > ?
                """,
                (repo_key, now - TOUCHED_FILE_TTL_SECONDS),
            ).fetchall()
        return {str(r["rel_path"]): float(r["touched_at_epoch"] or 0.0) for r in rows}

    def _enabled_git_workspaces(
        self,
        primary_workspace_path: str | Path | None = None,
        *,
        include_related: bool = True,
    ) -> list[dict[str, Any]]:
        discovered: dict[str, dict[str, Any]] = {}

        def _add(root: Path, workspace_id: str = "") -> None:
            info = discover_git_repo_info(root)
            if info is None:
                return
            rk = str(info["repo_key"])
            if rk in discovered:
                if workspace_id and not discovered[rk].get("workspace_id"):
                    discovered[rk]["workspace_id"] = workspace_id
                return
            ws_id = workspace_id
            if not ws_id:
                ws = self.sidecar.state.find_workspace(workspace_path=Path(info["repo_root"]), exact=False)
                ws_id = ws.workspace_id if ws is not None else info["repo_name"]
            discovered[rk] = {
                **info,
                "workspace_id": ws_id,
            }

        if primary_workspace_path is not None and str(primary_workspace_path).strip():
            _add(Path(primary_workspace_path))

        if include_related or not discovered:
            for ws in self.sidecar.state.list_workspaces():
                if ws.enabled and ws.root_path and Path(ws.root_path).exists():
                    _add(Path(ws.root_path), ws.workspace_id)

        return list(discovered.values())

    def sync_workspace_presence(
        self,
        workspace_path: str | Path | None = None,
        *,
        force: bool = False,
        all_workspaces: bool = True,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Sync local Git dirty-file snapshots to Broker using slot replacement & light heartbeats."""
        ready, reason = self._ensure_broker_principal()
        if not ready:
            return {"status": "skipped", "reason": reason}

        now = time.time() if now_epoch is None else float(now_epoch)
        identity = self.sidecar.state.get_identity()
        display_name = identity.display_name if identity else ""
        repos = self._enabled_git_workspaces(
            workspace_path,
            include_related=all_workspaces,
        )
        if not repos:
            return {"status": "ok", "synced": 0, "heartbeats": 0, "skipped": 0}

        synced_count = 0
        heartbeat_keys: list[str] = []
        skipped_count = 0
        details: list[dict[str, Any]] = []

        with closing(open_runtime_sqlite(self.db_path)) as db:
            prev_rows = {
                str(r["repo_key"]): dict(r)
                for r in db.execute("SELECT * FROM synced_repo_state").fetchall()
            }

        for repo in repos:
            rk = str(repo["repo_key"])
            repo_root = Path(repo["repo_root"])
            prev = prev_rows.get(rk)
            touched = self._agent_touched_map(rk, now=now)

            scan = scan_git_wip(repo_root, agent_touched_paths=touched, now_ts=now)
            if scan.get("status") != "ok":
                skipped_count += 1
                continue

            files = scan.get("files") or []
            canonical_digest_payload = json.dumps(
                {
                    "branch": scan.get("branch", ""),
                    "head_sha": scan.get("head_sha", ""),
                    "files": [
                        (f["path_key"], f["change_kind"], f["hotness"], f["provenance"], f["diff_hash"], f["meta_tag"])
                        for f in files
                    ],
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            snap_hash = sha256_text(canonical_digest_payload)[:24]

            if not force and prev is not None and prev.get("snapshot_hash") == snap_hash:
                if files and (now - float(prev.get("last_heartbeat_epoch") or 0.0)) >= HEARTBEAT_INTERVAL_SECONDS:
                    heartbeat_keys.append(rk)
                else:
                    skipped_count += 1
                continue

            res = self.sidecar.team.sync_conflict_presence(
                {
                    "repo_key": rk,
                    "repo_name": scan.get("repo_name", repo["repo_name"]),
                    "repo_root": str(repo_root).replace("\\", "/"),
                    "origin_url": str(scan.get("origin_url") or repo.get("origin_url") or ""),
                    "workspace_id": repo.get("workspace_id", ""),
                    "display_name": display_name,
                    "branch": scan.get("branch", "HEAD"),
                    "head_sha": scan.get("head_sha", ""),
                    "files": files,
                    "total_dirty_count": int(scan.get("total_dirty_count", len(files))),
                    "truncated": bool(scan.get("truncated", False)),
                }
            )
            if res.get("status") == "ok":
                synced_count += 1
                with runtime_sqlite_transaction(self.db_path) as db:
                    self._purge_local_expired(db, now)
                    db.execute(
                        """
                        INSERT OR REPLACE INTO synced_repo_state(
                            repo_key, repo_root, workspace_id, snapshot_hash,
                            index_mtime, head_mtime, file_count,
                            last_synced_epoch, last_heartbeat_epoch
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rk,
                            str(repo_root),
                            str(repo.get("workspace_id", "")),
                            snap_hash,
                            float(repo.get("index_mtime") or 0.0),
                            float(repo.get("head_mtime") or 0.0),
                            len(files),
                            now,
                            now,
                        ),
                    )
                details.append(
                    {
                        "repo_key": rk,
                        "repo_name": scan.get("repo_name", ""),
                        "file_count": len(files),
                        "filtered_noise_count": int(scan.get("filtered_noise_count", 0)),
                        "dropped_stale_count": int(scan.get("dropped_stale_count", 0)),
                        "action": res.get("action", "synced"),
                    }
                )

        if heartbeat_keys:
            hb_res = self.sidecar.team.heartbeat_conflict_presence(heartbeat_keys)
            if hb_res.get("status") == "ok":
                with runtime_sqlite_transaction(self.db_path) as db:
                    for rk in heartbeat_keys:
                        db.execute(
                            "UPDATE synced_repo_state SET last_heartbeat_epoch=? WHERE repo_key=?",
                            (now, rk),
                        )

        return {
            "status": "ok",
            "synced": synced_count,
            "heartbeats": len(heartbeat_keys),
            "skipped": skipped_count,
            "repos": details,
        }

    def clear_all_presence(self, *, repo_key: str = "") -> dict[str, Any]:
        ready, reason = self._ensure_broker_principal()
        if not ready:
            return {"status": "skipped", "reason": reason}
        res = self.sidecar.team.clear_conflict_presence(repo_key=repo_key)
        if res.get("status") == "ok":
            with runtime_sqlite_transaction(self.db_path) as db:
                if repo_key:
                    db.execute("DELETE FROM synced_repo_state WHERE repo_key=?", (repo_key,))
                else:
                    db.execute("DELETE FROM synced_repo_state")
        return res

    def _normalize_target_files_for_repo(
        self,
        repo_root: Path,
        target_files: Sequence[str] | None,
    ) -> list[str]:
        if not target_files:
            return []
        resolved_root = repo_root.resolve()
        out: list[str] = []
        seen: set[str] = set()
        for raw in target_files:
            raw_str = str(raw or "").strip()
            if not raw_str:
                continue
            cand = Path(raw_str)
            if cand.is_absolute():
                try:
                    rel = normalize_rel_path(str(cand.resolve().relative_to(resolved_root)))
                except ValueError:
                    continue
            else:
                rel = normalize_rel_path(raw_str)
            if not rel:
                continue
            key = canonical_path_key(rel)
            if key not in seen:
                seen.add(key)
                out.append(rel)
        return out

    def check_conflicts(
        self,
        workspace_path: str | Path = ".",
        *,
        target_files: Sequence[str] | None = None,
        include_related_repos: bool = True,
        include_stale: bool = False,
        sync_first: bool = True,
    ) -> dict[str, Any]:
        """Zero-disturbance file-level conflict radar across active Git repos + remote drift."""
        ready, reason = self._ensure_broker_principal()
        if not ready:
            return {"status": "unavailable", "reason": reason}

        if sync_first:
            try:
                self.sync_workspace_presence(
                    workspace_path,
                    all_workspaces=include_related_repos,
                )
            except Exception:
                pass

        repos = self._enabled_git_workspaces(
            workspace_path,
            include_related=include_related_repos,
        )
        if not repos:
            return {
                "status": "not_git_workspace",
                "reason": "no_git_repository_found",
                "has_conflicts": False,
                "peers": [],
                "repos": [],
            }

        now = time.time()
        explicit_targets = list(target_files or [])
        query_repos: list[dict[str, Any]] = []
        remote_drifts: list[dict[str, Any]] = []
        local_scan_meta: list[dict[str, Any]] = []

        for idx, repo in enumerate(repos):
            rk = str(repo["repo_key"])
            repo_root = Path(repo["repo_root"])
            touched = self._agent_touched_map(rk, now=now)
            scan = scan_git_wip(repo_root, agent_touched_paths=touched, now_ts=now)
            dirty_rel = [f["rel_path"] for f in (scan.get("files") or [])] if scan.get("status") == "ok" else []

            if explicit_targets:
                # Relative paths apply to the primary repo (idx == 0); absolute paths match whichever repo owns them.
                scoped = self._normalize_target_files_for_repo(
                    repo_root,
                    explicit_targets if idx == 0 else [p for p in explicit_targets if Path(str(p)).is_absolute()],
                )
                repo_targets = scoped
            else:
                repo_targets = dirty_rel

            local_scan_meta.append(
                {
                    "repo_key": rk,
                    "repo_name": repo["repo_name"],
                    "repo_root": str(repo_root),
                    "workspace_id": repo.get("workspace_id", ""),
                    "branch": repo.get("branch", "HEAD"),
                    "head_sha": repo.get("head_sha", ""),
                    "target_file_count": len(repo_targets),
                    "filtered_noise_count": int(scan.get("filtered_noise_count", 0)) if scan.get("status") == "ok" else 0,
                    "dropped_stale_count": int(scan.get("dropped_stale_count", 0)) if scan.get("status") == "ok" else 0,
                }
            )
            if not repo_targets:
                continue

            drift = check_remote_drift(repo_root, repo_targets)
            if drift.get("status") == "ok" and drift.get("drifted_files"):
                remote_drifts.append(
                    {
                        "repo_key": rk,
                        "repo_name": repo["repo_name"],
                        "upstream_ref": drift.get("upstream_ref", ""),
                        "files": drift["drifted_files"],
                    }
                )

            query_repos.append(
                {
                    "repo_key": rk,
                    "repo_name": repo["repo_name"],
                    "workspace_id": repo.get("workspace_id", ""),
                    "branch": repo.get("branch", "HEAD"),
                    "target_files": repo_targets,
                }
            )

        if not query_repos:
            return {
                "status": "ok",
                "has_conflicts": False,
                "peer_count": 0,
                "online_peer_count": 0,
                "repos": [],
                "peers": [],
                "remote_drift": remote_drifts,
                "suppressed_crowd_files": [],
                "scanned_repos": local_scan_meta,
                "reason": "no_local_dirty_or_target_files",
            }

        central = self.sidecar.team.check_conflicts(
            {
                "repos": query_repos,
                "include_stale": bool(include_stale),
            }
        )
        if central.get("status") != "ok":
            return {
                "status": str(central.get("status") or "error"),
                "reason": str(central.get("reason") or "broker_conflict_check_failed"),
                "remote_drift": remote_drifts,
                "scanned_repos": local_scan_meta,
            }

        # Group files by top-level directory/module when large for crisp AI/human reading.
        module_groups: dict[str, list[str]] = defaultdict(list)
        for repo_item in central.get("repos", []):
            rname = str(repo_item.get("repo_name") or "")
            for f in repo_item.get("files", []):
                rel = str(f.get("rel_path") or "")
                parts = rel.split("/")
                mod = f"{rname}/{'/'.join(parts[:2])}" if len(parts) >= 2 else f"{rname}/(root)"
                module_groups[mod].append(rel)

        return {
            **central,
            "remote_drift": remote_drifts,
            "has_remote_drift": bool(remote_drifts),
            "module_summary": {k: len(v) for k, v in sorted(module_groups.items())},
            "scanned_repos": local_scan_meta,
        }

    def _build_multi_party_recommendations(
        self,
        peers_detail: list[dict[str, Any]],
        merge_probes: dict[str, dict[str, Any]],
    ) -> list[str]:
        notes: list[str] = []
        file_owners: dict[str, list[str]] = defaultdict(list)
        for peer in peers_detail:
            uid = str(peer.get("user_id") or "")
            label = str(peer.get("display_name") or uid)
            status = str(peer.get("status") or "")
            for rel in peer.get("files", []):
                file_owners[rel].append(label)
            if status == "offline_unverified":
                notes.append(f"{label} 当前离线，其涉及的 {len(peer.get('files', []))} 个文件暂未拉取详情，请合并前核对。")
            elif status == "pending":
                notes.append(f"{label} 暂未响应弹窗，可稍后用 review_id 查询最新回收结果。")
            elif status == "declined":
                reason_note = str(peer.get("note") or "").strip()
                notes.append(
                    f"{label} 暂未共享差异" + (f"（对方备注：{reason_note}）" if reason_note else "，建议直接沟通确认合并顺序。")
                )
            elif status == "responded":
                probe = merge_probes.get(uid) or {}
                if peer.get("response_mode") == "patch":
                    conflicts = int(probe.get("conflict_file_count", 0))
                    auto_ok = int(probe.get("auto_mergeable_count", 0))
                    if conflicts > 0:
                        notes.append(f"与 {label} 存在 {conflicts} 个真实文本冲突文件（{auto_ok} 个可自动合并），建议通过意图投递约定先后提交顺序。")
                    elif auto_ok > 0:
                        notes.append(f"与 {label} 的 {auto_ok} 个文件经 Git 三方试合可自动合并，仍建议关注逻辑耦合。")
                elif peer.get("response_mode") == "ai_summary":
                    notes.append(f"已收到 {label} 本机 AI 查验摘要，请结合摘要核对字段/业务语义后再提交。")

        multi_way = [f for f, owners in file_owners.items() if len(owners) >= 2]
        if multi_way:
            notes.append(
                f"注意：{len(multi_way)} 个文件同时涉及 3 人及以上（如 {', '.join(multi_way[:3])}），建议改动最小的一方优先提交，其余人基于最新主干 rebase。"
            )
        return notes

    def _enrich_review_with_local_probes(
        self,
        review_data: dict[str, Any],
        *,
        repo_root: Path | None,
    ) -> dict[str, Any]:
        peers_out = list(review_data.get("peers") or [])
        merge_probes: dict[str, dict[str, Any]] = {}
        if repo_root is not None and repo_root.is_dir():
            for peer in peers_out:
                uid = str(peer.get("user_id") or "")
                patch_text = str(peer.get("patch_text") or "")
                if peer.get("response_mode") == "patch" and patch_text:
                    probe = probe_patch_merge_conflicts(
                        repo_root,
                        peer_head_sha=str(peer.get("head_sha") or ""),
                        peer_patch_text=patch_text,
                        overlap_paths=list(peer.get("files") or []),
                    )
                    merge_probes[uid] = probe
                    peer["merge_probe"] = probe

        recommendations = self._build_multi_party_recommendations(peers_out, merge_probes)
        review_data["peers"] = peers_out
        review_data["merge_probes"] = merge_probes
        review_data["recommendations"] = recommendations
        return review_data

    def review_conflicts(
        self,
        workspace_path: str | Path = ".",
        *,
        target_files: Sequence[str] | None = None,
        peers: Sequence[str] | None = None,
        exchange_mode: str = "auto",
        goal: str = "",
        wait_seconds: float = 30.0,
        include_related_repos: bool = True,
        include_stale: bool = False,
        force_fanout: bool = False,
        trigger_source: str = "ai",
    ) -> dict[str, Any]:
        """Run multi-peer conflict pre-review: check -> guardrails -> fan-out -> bounded wait -> merge probe."""
        if is_internal_conflict_review_env():
            return {
                "status": "blocked",
                "reason": "internal_conflict_review_reentry_blocked",
            }

        mode = str(exchange_mode or "auto").strip().casefold()
        if mode not in CONFLICT_EXCHANGE_MODES:
            return {"status": "invalid_request", "reason": f"invalid_exchange_mode:{mode}"}

        check = self.check_conflicts(
            workspace_path,
            target_files=target_files,
            include_related_repos=include_related_repos,
            include_stale=include_stale,
            sync_first=True,
        )
        if check.get("status") != "ok":
            return check
        if not check.get("has_conflicts"):
            return {
                "status": "clean",
                "has_conflicts": False,
                "message": "未发现与同事本地活跃改动的文件重合。",
                "remote_drift": check.get("remote_drift", []),
                "suppressed_crowd_files": check.get("suppressed_crowd_files", []),
            }

        all_peers = list(check.get("peers") or [])
        if peers:
            allowed_peer_tokens = {str(p).strip().casefold() for p in peers if str(p).strip()}
            selected_peers = [
                p
                for p in all_peers
                if str(p.get("user_id") or "").casefold() in allowed_peer_tokens
                or str(p.get("display_name") or "").casefold() in allowed_peer_tokens
            ]
        else:
            selected_peers = all_peers

        if not selected_peers:
            return {
                "status": "no_matching_peers",
                "has_conflicts": True,
                "available_peers": [
                    {"user_id": p["user_id"], "display_name": p["display_name"], "file_count": p["file_count"]}
                    for p in all_peers
                ],
            }

        # Initiator autonomy & max_auto_peers guardrails (only apply to automatic AI triggers unless force_fanout).
        trigger_policy = conflict_review_trigger_mode()
        max_peers = conflict_max_auto_peers()
        if trigger_source == "ai" and not force_fanout:
            if trigger_policy == "ask_sender":
                return {
                    "status": "needs_sender_confirmation",
                    "reason": "conflict_trigger_policy_ask_sender",
                    "peer_count": len(selected_peers),
                    "peers": selected_peers,
                    "remote_drift": check.get("remote_drift", []),
                    "hint": "请向用户确认后传入 force_fanout=true 发起多方预审。",
                }
            if trigger_policy == "high_risk_only" and not any(
                p.get("has_excel") or p.get("has_hot") for p in selected_peers
            ):
                return {
                    "status": "advisory_only",
                    "reason": "no_high_risk_conflicts",
                    "peer_count": len(selected_peers),
                    "peers": selected_peers,
                    "remote_drift": check.get("remote_drift", []),
                }
            if len(selected_peers) > max_peers and not peers:
                return {
                    "status": "needs_peer_selection",
                    "reason": "exceeds_max_auto_peers",
                    "max_auto_peers": max_peers,
                    "peer_count": len(selected_peers),
                    "peers": selected_peers,
                    "suppressed_crowd_files": check.get("suppressed_crowd_files", []),
                    "hint": f"命中同事数量 ({len(selected_peers)}) 超过自动扇出上限 ({max_peers})，请向用户确认并指定 peers 或 force_fanout=true。",
                }

        # Build per-repo review requests (usually 1 repo, or e.g. qz_luaworkspace + qz_config).
        repo_meta_by_key = {
            str(m["repo_key"]): m
            for m in (check.get("scanned_repos") or [])
            if isinstance(m, dict) and m.get("repo_key")
        }
        repo_peer_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in selected_peers:
            uid = str(p["user_id"])
            for rk, rel_files in (p.get("repos") or {}).items():
                if rel_files:
                    repo_peer_map[rk].append(
                        {
                            "user_id": uid,
                            "display_name": p.get("display_name", ""),
                            "files": list(rel_files),
                        }
                    )

        identity = self.sidecar.state.get_identity()
        requester_display = identity.display_name if identity else ""
        created_reviews: list[dict[str, Any]] = []
        now = time.time()

        for rk, peer_list in repo_peer_map.items():
            rmeta = repo_meta_by_key.get(rk, {})
            create_res = self.sidecar.team.create_conflict_review(
                {
                    "repo_key": rk,
                    "repo_name": rmeta.get("repo_name", rk),
                    "workspace_id": rmeta.get("workspace_id", ""),
                    "branch": rmeta.get("branch", "HEAD"),
                    "head_sha": rmeta.get("head_sha", ""),
                    "requester_display_name": requester_display,
                    "goal": str(goal or "").strip()[:600],
                    "exchange_mode": mode,
                    "peers": peer_list,
                }
            )
            if create_res.get("status") != "ok":
                continue
            rid = str(create_res["review_id"])
            repo_root_str = str(rmeta.get("repo_root") or "")
            with runtime_sqlite_transaction(self.db_path) as db:
                self._purge_local_expired(db, now)
                db.execute(
                    """
                    INSERT OR REPLACE INTO local_review_cache(
                        review_id, repo_key, repo_root, workspace_id, result_json, updated_at_epoch, expires_at_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rid,
                        rk,
                        repo_root_str,
                        str(rmeta.get("workspace_id", "")),
                        json.dumps(create_res, ensure_ascii=False),
                        now,
                        now + CONFLICT_REVIEW_TTL_DAYS * 86400.0,
                    ),
                )
            created_reviews.append(
                {
                    "review_id": rid,
                    "repo_key": rk,
                    "repo_root": repo_root_str,
                    "pending_peer_count": int(create_res.get("pending_peer_count", 0)),
                }
            )

        if not created_reviews:
            return {"status": "error", "reason": "failed_to_create_conflict_review"}

        # Bounded short-window wait for online peers to respond; never deadlocks on offline/away peers.
        bounded_wait = max(0.0, min(120.0, float(wait_seconds)))
        deadline = time.monotonic() + bounded_wait
        pending_ids = {
            item["review_id"]
            for item in created_reviews
            if item["pending_peer_count"] > 0
        }
        while pending_ids and time.monotonic() < deadline:
            time.sleep(min(0.4, max(0.05, deadline - time.monotonic())))
            done_now: set[str] = set()
            for rid in list(pending_ids):
                peek = self.sidecar.team.get_conflict_review_status(rid, consume_payloads=False)
                if peek.get("status") == "ok" and peek.get("review_status") == "completed":
                    done_now.add(rid)
            pending_ids -= done_now

        # Final fetch (consuming ephemeral patches) + local zero-pollution merge probe.
        final_reviews: list[dict[str, Any]] = []
        for item in created_reviews:
            rid = item["review_id"]
            status_res = self.get_review_status(rid, consume_payloads=True)
            if status_res.get("status") == "ok":
                final_reviews.append(status_res)

        primary = final_reviews[0] if len(final_reviews) == 1 else None
        all_done = all(r.get("review_status") == "completed" for r in final_reviews)
        return {
            "status": "ok",
            "review_status": "completed" if all_done else "partial",
            "review_id": primary["review_id"] if primary else final_reviews[0]["review_id"],
            "review_ids": [r["review_id"] for r in final_reviews],
            "reviews": final_reviews,
            **({"peers": primary["peers"], "recommendations": primary.get("recommendations", [])} if primary else {}),
            "remote_drift": check.get("remote_drift", []),
            "suppressed_crowd_files": check.get("suppressed_crowd_files", []),
        }

    def get_review_status(
        self,
        review_id: str,
        *,
        consume_payloads: bool = True,
    ) -> dict[str, Any]:
        """Fetch latest multi-peer review status and run local merge probes on any newly arrived patches."""
        ready, reason = self._ensure_broker_principal()
        if not ready:
            return {"status": "unavailable", "reason": reason}
        clean_id = validate_conflict_review_id(review_id)
        res = self.sidecar.team.get_conflict_review_status(clean_id, consume_payloads=consume_payloads)
        if res.get("status") != "ok":
            return res

        repo_root: Path | None = None
        cached_probes: dict[str, Any] = {}
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                "SELECT repo_root, result_json FROM local_review_cache WHERE review_id=?",
                (clean_id,),
            ).fetchone()
            if row is not None:
                if str(row["repo_root"] or "").strip():
                    repo_root = Path(str(row["repo_root"]))
                try:
                    prev_data = json.loads(str(row["result_json"] or "{}"))
                    cached_probes = prev_data.get("merge_probes") or {}
                except ValueError:
                    cached_probes = {}
        if repo_root is None:
            for ws in self._enabled_git_workspaces(include_related=True):
                if ws.get("repo_key") == res.get("repo_key"):
                    repo_root = Path(ws["repo_root"])
                    break

        enriched = self._enrich_review_with_local_probes(res, repo_root=repo_root)
        # Preserve previously computed merge probes if ephemeral patch was consumed in an earlier poll.
        for peer in enriched.get("peers", []):
            uid = str(peer.get("user_id") or "")
            if "merge_probe" not in peer and uid in cached_probes:
                peer["merge_probe"] = cached_probes[uid]
                enriched.setdefault("merge_probes", {})[uid] = cached_probes[uid]
        enriched["recommendations"] = self._build_multi_party_recommendations(
            enriched.get("peers", []),
            enriched.get("merge_probes", {}),
        )

        now = time.time()
        # Strip raw patch_text before caching locally so local cache stays tiny too.
        cache_copy = json.loads(json.dumps(enriched, ensure_ascii=False))
        for peer in cache_copy.get("peers", []):
            peer.pop("patch_text", None)
        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_local_expired(db, now)
            db.execute(
                """
                INSERT OR REPLACE INTO local_review_cache(
                    review_id, repo_key, repo_root, workspace_id, result_json, updated_at_epoch, expires_at_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_id,
                    str(enriched.get("repo_key") or ""),
                    str(repo_root) if repo_root else "",
                    str(enriched.get("workspace_id") or ""),
                    json.dumps(cache_copy, ensure_ascii=False),
                    now,
                    now + CONFLICT_REVIEW_TTL_DAYS * 86400.0,
                ),
            )
        return enriched

    # --- Receiver-side: short-TTL grant cache & bundled patch / AI-summary response ---

    def save_short_grant(
        self,
        *,
        requester_user_id: str,
        repo_key: str,
        files: Sequence[str],
        mode: str = "patch",
        ttl_seconds: float = CONFLICT_GRANT_TTL_SECONDS,
        now_epoch: float | None = None,
    ) -> int:
        now = time.time() if now_epoch is None else float(now_epoch)
        expires_at = now + max(60.0, float(ttl_seconds))
        rows = [
            (str(requester_user_id), str(repo_key), canonical_path_key(f), str(mode), expires_at)
            for f in files
            if normalize_rel_path(f)
        ]
        if not rows:
            return 0
        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_local_expired(db, now)
            db.executemany(
                """
                INSERT OR REPLACE INTO conflict_grants(
                    requester_user_id, repo_key, path_key, mode, expires_at_epoch
                ) VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    def has_active_patch_grant(
        self,
        *,
        requester_user_id: str,
        repo_key: str,
        files: Sequence[str],
        now_epoch: float | None = None,
    ) -> bool:
        keys = [canonical_path_key(f) for f in files if normalize_rel_path(f)]
        if not keys:
            return False
        now = time.time() if now_epoch is None else float(now_epoch)
        placeholders = ",".join("?" for _ in keys)
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                f"""
                SELECT path_key FROM conflict_grants
                WHERE requester_user_id=? AND repo_key=? AND mode='patch'
                  AND expires_at_epoch > ? AND path_key IN ({placeholders})
                """,
                (str(requester_user_id), str(repo_key), now, *keys),
            ).fetchall()
        granted = {str(r["path_key"]) for r in rows}
        return all(k in granted for k in keys)

    def _find_local_repo_for_key(self, repo_key: str, workspace_id: str = "") -> Path | None:
        for repo in self._enabled_git_workspaces(include_related=True):
            if repo_key and repo.get("repo_key") == repo_key:
                return Path(repo["repo_root"])
        if workspace_id:
            ws = self.sidecar.state.find_workspace(workspace_id=workspace_id)
            if ws is not None and ws.root_path and Path(ws.root_path).is_dir():
                return Path(ws.root_path)
        return None

    def can_auto_respond_from_grant(self, notification: Mapping[str, Any]) -> bool:
        review_id = str(notification.get("review_id") or "").strip()
        requester_uid = str(notification.get("requester_user_id") or "").strip()
        repo_key = str(notification.get("repo_key") or "").strip()
        files = [str(f) for f in (notification.get("files") or []) if str(f).strip()]
        if not review_id or not requester_uid or not repo_key or not files:
            return False
        if any(is_excel_config_path(f) for f in files):
            return False
        return self.has_active_patch_grant(
            requester_user_id=requester_uid,
            repo_key=repo_key,
            files=files,
        )

    def try_auto_respond_from_grant(self, notification: Mapping[str, Any]) -> dict[str, Any] | None:
        """Auto-respond with bundled git diff patch if an active 2h grant covers all requested text files."""
        if not self.can_auto_respond_from_grant(notification):
            return None
        review_id = str(notification.get("review_id") or "").strip()
        requester_uid = str(notification.get("requester_user_id") or "").strip()
        repo_key = str(notification.get("repo_key") or "").strip()
        files = [str(f) for f in (notification.get("files") or []) if str(f).strip()]
        return self.respond_to_review_request(
            review_id=review_id,
            response_mode="patch",
            repo_key=repo_key,
            workspace_id=str(notification.get("workspace_id") or ""),
            files=files,
            requester_user_id=requester_uid,
            note="已按 2 小时内短期授权自动回传差异补丁",
        )

    def respond_to_review_request(
        self,
        *,
        review_id: str,
        response_mode: str,
        repo_key: str = "",
        workspace_id: str = "",
        files: Sequence[str] = (),
        requester_user_id: str = "",
        requester_display_name: str = "",
        goal: str = "",
        note: str = "",
        summary_text: str = "",
        remember_grant: bool = False,
        grant_ttl_seconds: float = CONFLICT_GRANT_TTL_SECONDS,
        agent: str = "codex",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Execute peer's chosen response: bundled git patch, local AI review (with qz_gateway MCP), or decline."""
        ready, reason = self._ensure_broker_principal()
        if not ready:
            return {"status": "unavailable", "reason": reason}
        clean_id = validate_conflict_review_id(review_id)
        mode = str(response_mode or "").strip().casefold()

        if mode == "declined":
            return self.sidecar.team.respond_conflict_review(
                {
                    "review_id": clean_id,
                    "response_mode": "declined",
                    "note": str(note or "暂不共享，请直接沟通确认"),
                }
            )

        local_repo = self._find_local_repo_for_key(repo_key, workspace_id)
        norm_files = [normalize_rel_path(str(f)) for f in files if normalize_rel_path(str(f))]

        if mode == "patch":
            if local_repo is None:
                return {"status": "error", "reason": "local_git_repo_not_found"}
            bundle = build_bundled_git_diff_patch(local_repo, norm_files)
            if bundle.get("status") != "ok":
                return bundle
            if remember_grant and requester_user_id and repo_key and norm_files:
                self.save_short_grant(
                    requester_user_id=requester_user_id,
                    repo_key=repo_key,
                    files=norm_files,
                    mode="patch",
                    ttl_seconds=grant_ttl_seconds,
                )
            return self.sidecar.team.respond_conflict_review(
                {
                    "review_id": clean_id,
                    "response_mode": "patch",
                    "branch": bundle.get("branch", ""),
                    "head_sha": bundle.get("head_sha", ""),
                    "patch_text": bundle.get("patch_text", ""),
                    "files_included": bundle.get("files_included", []),
                    "files_skipped": bundle.get("files_skipped", []),
                    "truncated": bool(bundle.get("truncated", False)),
                    "note": str(note or ""),
                }
            )

        if mode == "ai_summary":
            # If caller already computed a summary (e.g. from callback or direct API/test), submit immediately.
            if summary_text.strip():
                info = discover_git_repo_info(local_repo) if local_repo else None
                return self.sidecar.team.respond_conflict_review(
                    {
                        "review_id": clean_id,
                        "response_mode": "ai_summary",
                        "branch": (info or {}).get("branch", ""),
                        "head_sha": (info or {}).get("head_sha", ""),
                        "summary_text": summary_text.strip(),
                        "note": str(note or ""),
                    }
                )

            # Launch peer's normal local Agent in quick_query mode (preserving MCP servers such as qz_gateway
            # Excel MCP!) with strict read-only & anti-loop env flag.
            if local_repo is None:
                return {"status": "error", "reason": "local_git_repo_not_found"}
            has_excel = any(is_excel_config_path(f) for f in norm_files)
            prompt = build_conflict_ai_review_prompt(
                review_id=clean_id,
                requester_user_id=requester_user_id,
                requester_display_name=requester_display_name,
                repo_label=local_repo.name,
                files=norm_files,
                goal=goal,
                has_excel=has_excel,
            )
            identity = self.sidecar.state.get_identity()
            actor_uid = identity.user_id if identity else ""
            callback_url, callback_token = self.sidecar.collaboration._sidecar_callback_connection()
            launch = self.sidecar.collaboration.launcher.launch(
                actor_user_id=actor_uid,
                agent=str(agent or "codex").strip().casefold(),
                workspace_path=local_repo,
                prompt_text=prompt,
                handoff_id=clean_id,
                thread_id=clean_id,
                mode="quick_query",
                auto_reply_on_exit=True,
                sidecar_callback_url=callback_url,
                sidecar_token=callback_token,
                window_title=f"shared-context 冲突查验 | {local_repo.name}",
                extra_env={INTERNAL_CONFLICT_REVIEW_ENV: "1"},
                dry_run=dry_run,
            )
            return {
                "status": str(launch.get("status") or "error"),
                "review_id": clean_id,
                "response_mode": "ai_summary",
                "launch": launch,
            }

        return {"status": "invalid_request", "reason": f"unsupported_conflict_response_mode:{mode}"}
