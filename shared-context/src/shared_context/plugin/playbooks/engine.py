"""Lean Playbooks extraction route engine (v4 replacement for user_distillation).

Pipeline per workspace:
  Stage 0: Zero-LLM fast filter on SessionWorkflowTrace (drops 80%+ fluff)
  Stage 1: Single structured LLM call (distill + deduplicate against existing)
  Stage 2: Deterministic grounding/privacy gate -> local MD mirror + central PUT

Local state is ONE tiny cursor JSON file (``runtime/playbooks/cursors.json``).
Deleting it simply re-scans recent 14 days of transcripts safely.
"""

from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Any, Callable, Mapping

from ...contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ...contracts.paths import ContextPaths
from ...contracts.playbooks import (
    PLAYBOOK_KINDS,
    PLAYBOOK_ROUTE_SCOPE,
    SessionWorkflowTrace,
    infer_playbook_lifecycle_stage,
    make_playbook_id,
    normalize_lifecycle_stage,
    normalize_playbook_payload,
    render_markdown_document,
    safe_doc_slug,
    safe_path_segment,
)
from ...contracts.storage import atomic_write_bytes
from ...contracts.utils import now_iso
from ..conversation_sources import AgentHistoryResolverRegistry
from ..state import LocalState
from .anchor_health import (
    ANCHOR_HEALTH_INTERVAL_SECONDS,
    AnchorHealthThrottleStore,
    evaluate_playbooks_anchor_health,
)
from .llm import PlaybookDistillerLLM
from .trace_extractor import (
    discover_workspace_transcript_files,
    extract_trace_from_jsonl,
    filter_verified_skill_paths,
)


PLAYBOOK_SUBSCRIPTIONS = frozenset(
    {
        "workspace_enabled",
        "workspace_opened",
        "agent_turn_completed",
        "agent_session_ended",
        "agent_window_long_silence_observed",
        "service_reconcile",
        "explicit_refresh",
    }
)
PLAYBOOK_LOOKBACK_DAYS = 30
PLAYBOOK_MAX_SESSIONS_PER_PASS = 10
MIN_BACKGROUND_BATCH_SESSIONS = 3


def _union_ordered(existing: Any, incoming: Any, *, limit: int = 24) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for seq in (existing or [], incoming or []):
        for item in seq:
            cleaned = str(item or "").strip()
            if not cleaned:
                continue
            key = cleaned.casefold()
            if key not in seen:
                seen.add(key)
                out.append(cleaned)
                if len(out) >= limit:
                    return out
    return out


def _extract_anchor_tokens(skills: list[str], tools: list[str]) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in [*skills, *tools]:
        text = str(raw or "").strip()
        if not text:
            continue
        p = Path(text.replace("\\", "/"))
        name = p.name
        cand = p.parent.name if name.casefold() == "skill.md" and p.parent.name else name
        if len(cand) < 4:
            continue
        key = cand.casefold()
        if key not in seen:
            seen.add(key)
            tokens.append(cand)
    return tokens


def _merge_update_preserving_existing(
    payload: dict[str, Any],
    existing_pb: Mapping[str, Any],
) -> dict[str, Any]:
    """Deterministically merge an AI update into an existing Playbook without losing data.

    Protects confirmed status, user visibility, existing skill/tool anchors, and
    prevents destructive body overwrites when a new batch misses earlier habits.
    """

    merged = dict(payload)
    ex_status = str(existing_pb.get("status") or "draft").strip().casefold()
    if ex_status == "confirmed":
        merged["status"] = "confirmed"
        # Preserve human-confirmed title so background runs never rename it unexpectedly
        ex_title = str(existing_pb.get("title") or "").strip()
        if ex_title:
            merged["title"] = ex_title
    ex_vis = str(existing_pb.get("visibility") or "").strip().casefold()
    if ex_vis in {"project", "team", "private"}:
        merged["visibility"] = ex_vis

    merged["skills_used"] = _union_ordered(
        existing_pb.get("skills_used"), payload.get("skills_used"), limit=24
    )
    merged["tools_used"] = _union_ordered(
        existing_pb.get("tools_used"), payload.get("tools_used"), limit=24
    )
    merged["touched_patterns"] = _union_ordered(
        existing_pb.get("touched_patterns"), payload.get("touched_patterns"), limit=24
    )
    merged["triggers"] = _union_ordered(
        existing_pb.get("triggers"), payload.get("triggers"), limit=16
    )
    merged["tags"] = _union_ordered(
        existing_pb.get("tags"), payload.get("tags"), limit=16
    )
    merged["error_signatures"] = _union_ordered(
        existing_pb.get("error_signatures"), payload.get("error_signatures"), limit=8
    )
    in_stage = normalize_lifecycle_stage(payload.get("lifecycle_stage"))
    ex_stage = normalize_lifecycle_stage(existing_pb.get("lifecycle_stage"))
    if in_stage != "any":
        merged["lifecycle_stage"] = in_stage
    elif ex_stage != "any":
        merged["lifecycle_stage"] = ex_stage

    ex_body = str(existing_pb.get("body") or "").strip()
    new_body = str(payload.get("body") or "").strip()
    if ex_body:
        ex_body_lower = ex_body.casefold()
        new_body_lower = new_body.casefold()
        anchors_in_ex = [
            tok
            for tok in _extract_anchor_tokens(
                list(existing_pb.get("skills_used") or []),
                list(existing_pb.get("tools_used") or []),
            )
            if tok.casefold() in ex_body_lower
        ]
        lost_anchors = [tok for tok in anchors_in_ex if tok.casefold() not in new_body_lower]
        shrank_heavily = len(new_body) < int(len(ex_body) * 0.8)
        if lost_anchors or shrank_heavily:
            # Circuit breaker: NEVER lose previously distilled rules/skills!
            # Keep existing body intact and append only genuinely new non-duplicate lines.
            ex_lines = {line.strip().casefold() for line in ex_body.splitlines() if line.strip()}
            novel_lines = [
                line
                for line in new_body.splitlines()
                if line.strip() and line.strip().casefold() not in ex_lines
            ]
            if novel_lines:
                merged["body"] = (
                    ex_body
                    + "\n\n### 补充实战要点（跨会话增量合并）\n"
                    + "\n".join(novel_lines[:30])
                )
            else:
                merged["body"] = ex_body
    return merged


def passes_fast_filter(trace: SessionWorkflowTrace) -> tuple[bool, str]:
    """Stage 0 zero-LLM filter: keep only sessions with concrete workflow or correction signal."""

    if trace.turn_count < 1 or not trace.user_goal.strip():
        return False, "empty_session"
    has_tools = len(trace.tools_invoked) >= 2
    has_any_tool = len(trace.tools_invoked) >= 1
    has_skills = len(trace.skills_and_rules_read) >= 1
    has_touched = len(trace.touched_patterns) >= 1
    has_verify = len(trace.verification_signals) >= 1
    corrections = len(trace.human_corrections)

    # Strong workflow trace: multiple tools + real file changes or verification
    if trace.error_signatures:
        return True, "resolved_pitfall"
    if has_tools and (has_touched or has_verify):
        return True, "workflow_trace"
    # Skill/rule guided real work
    if has_skills and (has_any_tool or has_touched):
        return True, "skill_guided_work"
    # Human correction backed by real tools, skills, or touched files
    if corrections >= 1 and (has_any_tool or has_skills or has_touched):
        return True, "grounded_human_correction"
    # Repeated explicit corrections in a multi-turn session
    if corrections >= 2 and trace.turn_count >= 3:
        return True, "repeated_human_corrections"
    return False, "low_signal_chat"


class PlaybookCursorStore:
    """Single lightweight JSON file tracking which transcript revisions were processed."""

    def __init__(self, paths: ContextPaths) -> None:
        self.path = paths.runtime / "playbooks" / "cursors.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def load(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            if not self.path.is_file():
                return {}
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                return dict(data.get("cursors") or {}) if isinstance(data, dict) else {}
            except (OSError, ValueError):
                return {}

    def is_processed(self, key: str, mtime_ns: int, size_bytes: int) -> bool:
        entry = self.load().get(key)
        if not isinstance(entry, dict):
            return False
        return (
            int(entry.get("mtime_ns", -1)) == int(mtime_ns)
            and int(entry.get("size_bytes", -1)) == int(size_bytes)
        )

    def mark(
        self,
        key: str,
        *,
        mtime_ns: int,
        size_bytes: int,
        action: str,
        reason: str = "",
        playbook_id: str = "",
    ) -> None:
        with self._lock:
            cursors = self.load()
            cursors[key] = {
                "mtime_ns": int(mtime_ns),
                "size_bytes": int(size_bytes),
                "action": action,
                "reason": reason[:200],
                "playbook_id": playbook_id,
                "processed_at": now_iso(),
            }
            # Bound cursor map size
            if len(cursors) > 2000:
                sorted_keys = sorted(
                    cursors,
                    key=lambda k: str(cursors[k].get("processed_at", "")),
                )
                for old_key in sorted_keys[: len(cursors) - 1500]:
                    cursors.pop(old_key, None)
            payload = {"schema_version": 1, "cursors": cursors}
            atomic_write_bytes(
                self.path,
                json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            )


class PlaybooksRouteEngine:
    """Background & on-demand personal workflow distillation route (v4)."""

    route_scope = PLAYBOOK_ROUTE_SCOPE
    subscriptions = PLAYBOOK_SUBSCRIPTIONS

    def __init__(
        self,
        state: LocalState,
        *,
        central_client: Any = None,
        llm: PlaybookDistillerLLM | None = None,
        resolver_registry: AgentHistoryResolverRegistry | None = None,
        project_resolver: Callable[[WorkspaceRecord], str] | None = None,
    ) -> None:
        self.state = state
        self.paths = state.paths
        self.central_client = central_client
        self.llm = llm or PlaybookDistillerLLM()
        self.resolver_registry = resolver_registry
        self.project_resolver = project_resolver
        self.cursors = PlaybookCursorStore(self.paths)
        self.anchor_throttle = AnchorHealthThrottleStore(self.paths)
        self.local_mirror_root = self.paths.local_resources_root / "playbooks"
        self.local_mirror_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def accepts(self, event: ContextEvent) -> bool:
        return event.action in self.subscriptions

    def _resolve_project_id(self, workspace: WorkspaceRecord) -> str:
        if self.project_resolver is not None:
            try:
                pid = str(self.project_resolver(workspace) or "").strip()
                if pid:
                    return pid
            except Exception:
                pass
        return str(workspace.workspace_id or "").strip()

    def _fetch_existing_playbooks(
        self,
        identity: Identity,
        project_id: str,
    ) -> list[dict[str, Any]]:
        if self.central_client is not None and hasattr(self.central_client, "list_playbooks"):
            try:
                res = self.central_client.list_playbooks(
                    project_id=project_id,
                    owner_user_id=identity.user_id,
                    include_body=True,
                )
                if isinstance(res, dict) and res.get("status") == "ok":
                    return list(res.get("playbooks") or [])
            except Exception:
                pass
        return []

    def _write_local_mirror(self, playbook: Mapping[str, Any]) -> Path:
        pb_id = str(playbook.get("id") or "")
        proj = safe_path_segment(str(playbook.get("project_id") or "_personal"))
        slug = safe_doc_slug(str(playbook.get("title") or pb_id))
        body = str(playbook.get("body") or "")
        fm = {k: v for k, v in playbook.items() if k != "body"}
        target = self.local_mirror_root / proj / f"{slug}__{pb_id}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, render_markdown_document(fm, body).encode("utf-8"))
        return target

    def _validate_distilled_output(
        self,
        raw: Mapping[str, Any],
        trace: SessionWorkflowTrace,
        existing_ids: set[str],
        *,
        workspace_root: Path | None = None,
    ) -> tuple[str, dict[str, Any] | None, str]:
        """Return (action, normalized_payload_or_none, reason)."""

        action = str(raw.get("action") or "skip").strip().casefold()
        if action not in {"skip", "create", "update"}:
            return "skip", None, "invalid_llm_action"
        if action == "skip":
            return "skip", None, str(raw.get("skip_reason") or "llm_skipped")

        grounding = raw.get("grounding_check") if isinstance(raw.get("grounding_check"), Mapping) else {}
        anchors = [
            str(x).strip()
            for x in (grounding.get("concrete_anchors") or [])
            if str(x).strip()
        ]
        tools_used = [str(x).strip() for x in (raw.get("tools_used") or []) if str(x).strip()]
        raw_skills = [str(x).strip() for x in (raw.get("skills_used") or []) if str(x).strip()]
        skills_used = (
            filter_verified_skill_paths(raw_skills, workspace_root)
            if workspace_root is not None
            else raw_skills
        )
        touched = [str(x).strip() for x in (raw.get("touched_patterns") or []) if str(x).strip()]
        err_sigs = [str(x).strip() for x in (raw.get("error_signatures") or []) if str(x).strip()]
        why_non_generic = str(grounding.get("why_non_generic") or "").strip()

        # Hard anti-fluff gate: must have concrete anchors or tools/skills/patterns/error_signatures!
        if not (anchors or tools_used or skills_used or touched or err_sigs):
            return "skip", None, "rejected_missing_concrete_anchors"
        if len(why_non_generic) < 6:
            return "skip", None, "rejected_missing_non_generic_rationale"

        title = str(raw.get("title") or "").strip()
        body = str(raw.get("body_markdown") or "").strip()
        if not title or len(body) < 30:
            return "skip", None, "rejected_empty_body"

        target_id = str(raw.get("target_playbook_id") or "").strip()
        if action == "update" and target_id not in existing_ids:
            action = "create"
            target_id = ""

        kind = str(raw.get("kind") or "workflow").strip().casefold()
        if kind not in PLAYBOOK_KINDS:
            kind = "workflow"

        summary_text = str(raw.get("summary") or "").strip()
        triggers_list = list(raw.get("triggers") or [])
        payload = {
            "id": target_id,
            "project_id": trace.project_id,
            "kind": kind,
            "status": "draft",
            "visibility": "project" if trace.project_id else "private",
            "title": title,
            "summary": summary_text,
            "triggers": triggers_list,
            "tools_used": tools_used or trace.tools_invoked[:8],
            "skills_used": skills_used or trace.skills_and_rules_read[:8],
            "touched_patterns": touched or trace.touched_patterns[:8],
            "error_signatures": err_sigs or (trace.error_signatures[:8] if kind == "guardrail" else []),
            "lifecycle_stage": infer_playbook_lifecycle_stage(
                title=title,
                summary=summary_text,
                triggers=triggers_list,
                body=body,
                explicit=raw.get("lifecycle_stage", ""),
            ),
            "body": body,
        }
        return action, payload, "grounded_playbook"

    def distill_workspace(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        dry_run: bool = False,
        max_sessions: int = PLAYBOOK_MAX_SESSIONS_PER_PASS,
        min_sessions: int = 1,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Scan recent workspace sessions, filter, distill, and push to central."""

        guard = execution_guard or (lambda: None)
        guard()
        if not policies.route_enabled or not policies.distill_enabled:
            return {
                "status": "disabled",
                "route_scope": self.route_scope,
                "scanned": 0,
                "created": [],
                "updated": [],
                "skipped": [],
            }

        project_id = self._resolve_project_id(workspace)
        ws_root = Path(workspace.root_path).resolve() if workspace.root_path else None
        transcripts = discover_workspace_transcript_files(
            workspace,
            lookback_days=PLAYBOOK_LOOKBACK_DAYS,
            limit=max(8, max_sessions * 6),
            resolver_registry=self.resolver_registry,
        )

        created: list[dict[str, Any]] = []
        updated: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[str] = []
        llm_calls = 0

        existing = self._fetch_existing_playbooks(identity, project_id)
        existing_by_id: dict[str, dict[str, Any]] = {
            str(item.get("id") or ""): dict(item)
            for item in existing
            if item.get("id")
        }
        existing_ids = set(existing_by_id.keys())
        project_display = (
            getattr(workspace, "display_name", "") or workspace.workspace_id or project_id
        )

        # Stage 0: Collect passing traces across recent sessions first
        batch_entries: list[tuple[str, int, int, SessionWorkflowTrace]] = []
        with self._lock:
            for agent_name, path in transcripts:
                guard()
                if len(batch_entries) >= max(1, int(max_sessions)):
                    break
                try:
                    stat = path.stat()
                except OSError:
                    continue
                cursor_key = f"{agent_name}:{path.resolve()}"
                if not dry_run and self.cursors.is_processed(
                    cursor_key, int(stat.st_mtime_ns), int(stat.st_size)
                ):
                    continue

                trace = extract_trace_from_jsonl(
                    path,
                    agent_name=agent_name,
                    workspace_id=workspace.workspace_id,
                    project_id=project_id,
                    workspace_root=ws_root,
                )
                if trace is None:
                    if not dry_run:
                        self.cursors.mark(
                            cursor_key,
                            mtime_ns=int(stat.st_mtime_ns),
                            size_bytes=int(stat.st_size),
                            action="skip",
                            reason="empty_or_internal",
                        )
                    continue

                ok, filter_reason = passes_fast_filter(trace)
                if not ok:
                    skipped.append({"session": trace.session_key, "reason": filter_reason})
                    if not dry_run:
                        self.cursors.mark(
                            cursor_key,
                            mtime_ns=int(stat.st_mtime_ns),
                            size_bytes=int(stat.st_size),
                            action="skip",
                            reason=filter_reason,
                        )
                    continue

                batch_entries.append((cursor_key, int(stat.st_mtime_ns), int(stat.st_size), trace))

            # Stage 1: Cross-session batch synthesis (default) vs single-trace custom callable (unit tests)
            use_batch = self.llm.callable is None and len(batch_entries) >= 1
            if use_batch and existing_ids and len(batch_entries) < max(1, int(min_sessions)):
                skipped.append(
                    {
                        "session": "batch",
                        "reason": f"deferred_below_min_batch:{len(batch_entries)}<{int(min_sessions)}",
                    }
                )
                use_batch = False
                batch_entries = []
            if use_batch:
                batch_traces = [entry[3] for entry in batch_entries]
                llm_calls += 1
                try:
                    batch_raw = self.llm.distill_batch(
                        batch_traces,
                        existing,
                        project_name=project_display,
                        owner_role=identity.job_title,
                    )
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}:{exc}")
                    batch_raw = {}

                for sr in batch_raw.get("skipped_reasons") or []:
                    if str(sr).strip():
                        skipped.append({"session": "batch", "reason": str(sr).strip()})

                # Merge fallback anchor trace for validation
                anchor_trace = SessionWorkflowTrace(
                    session_key="batch",
                    workspace_id=workspace.workspace_id,
                    project_id=project_id,
                    agent_name=batch_traces[0].agent_name,
                    occurred_at=batch_traces[0].occurred_at,
                    user_goal=batch_traces[0].user_goal,
                    skills_and_rules_read=list(
                        dict.fromkeys(s for tr in batch_traces for s in tr.skills_and_rules_read)
                    )[:16],
                    tools_invoked=list(
                        dict.fromkeys(t for tr in batch_traces for t in tr.tools_invoked)
                    )[:16],
                    touched_patterns=list(
                        dict.fromkeys(p for tr in batch_traces for p in tr.touched_patterns)
                    )[:12],
                    error_signatures=list(
                        dict.fromkeys(e for tr in batch_traces for e in tr.error_signatures)
                    )[:8],
                )
                persisted_ids: list[str] = []
                for raw_item in (batch_raw.get("playbooks") or [])[:4]:
                    if not isinstance(raw_item, Mapping):
                        continue
                    action, payload, reason = self._validate_distilled_output(
                        raw_item, anchor_trace, existing_ids, workspace_root=ws_root
                    )
                    if action == "skip" or payload is None:
                        skipped.append({"session": "batch", "reason": reason})
                        continue
                    if action == "update" and payload.get("id") in existing_by_id:
                        prior = existing_by_id[str(payload["id"])]
                        payload = _merge_update_preserving_existing(payload, prior)
                        payload["source_session_count"] = int(
                            prior.get("source_session_count", 0) or 0
                        ) + len(batch_traces)
                    else:
                        payload["source_session_count"] = len(batch_traces)
                    normalized = normalize_playbook_payload(
                        payload,
                        owner_user_id=identity.user_id,
                        owner_name=identity.display_name,
                        owner_role=identity.job_title,
                    )
                    pb_id = normalized["id"] or make_playbook_id(
                        identity.user_id, project_id, str(normalized["frontmatter"]["title"])
                    )
                    pb_obj = {
                        **normalized["frontmatter"],
                        "id": pb_id,
                        "source_session_count": int(payload["source_session_count"]),
                        "body": normalized["body"],
                    }
                    if dry_run:
                        existing_ids.add(pb_id)
                        existing_by_id[pb_id] = pb_obj
                        existing = list(existing_by_id.values())
                        (updated if action == "update" else created).append(pb_obj)
                        persisted_ids.append(pb_id)
                        continue
                    self._write_local_mirror(pb_obj)
                    pushed_playbook = pb_obj
                    if (
                        policies.upload_enabled
                        and self.central_client is not None
                        and hasattr(self.central_client, "upsert_playbook")
                    ):
                        try:
                            res = self.central_client.upsert_playbook(pb_obj)
                            if isinstance(res, dict) and isinstance(res.get("playbook"), dict):
                                pushed_playbook = res["playbook"]
                        except Exception as exc:
                            errors.append(f"central_upsert_failed:{type(exc).__name__}:{exc}")
                    final_id = str(pushed_playbook.get("id") or pb_id)
                    existing_ids.add(final_id)
                    existing_by_id[final_id] = dict(pushed_playbook)
                    existing = list(existing_by_id.values())
                    (updated if action == "update" else created).append(pushed_playbook)
                    persisted_ids.append(final_id)

                if not dry_run and not errors:
                    primary_pb_id = persisted_ids[0] if persisted_ids else ""
                    for cursor_key, mtime_ns, size_bytes, _tr in batch_entries:
                        self.cursors.mark(
                            cursor_key,
                            mtime_ns=mtime_ns,
                            size_bytes=size_bytes,
                            action="distilled_batch" if persisted_ids else "skip",
                            reason="cross_session_synthesis",
                            playbook_id=primary_pb_id,
                        )
            else:
                for cursor_key, mtime_ns, size_bytes, trace in batch_entries:
                    guard()
                    llm_calls += 1
                    try:
                        raw = self.llm.distill(
                            trace,
                            existing,
                            project_name=project_display,
                        )
                    except Exception as exc:
                        errors.append(f"{type(exc).__name__}:{exc}")
                        continue

                    action, payload, reason = self._validate_distilled_output(
                        raw, trace, existing_ids, workspace_root=ws_root
                    )
                    if action == "skip" or payload is None:
                        skipped.append({"session": trace.session_key, "reason": reason})
                        if not dry_run:
                            self.cursors.mark(
                                cursor_key,
                                mtime_ns=mtime_ns,
                                size_bytes=size_bytes,
                                action="skip",
                                reason=reason,
                            )
                        continue

                    if action == "update" and payload.get("id") in existing_by_id:
                        payload = _merge_update_preserving_existing(
                            payload, existing_by_id[str(payload["id"])]
                        )
                    normalized = normalize_playbook_payload(
                        payload,
                        owner_user_id=identity.user_id,
                        owner_name=identity.display_name,
                        owner_role=identity.job_title,
                    )
                    pb_id = normalized["id"] or make_playbook_id(
                        identity.user_id, project_id, str(normalized["frontmatter"]["title"])
                    )
                    pb_obj = {
                        **normalized["frontmatter"],
                        "id": pb_id,
                        "body": normalized["body"],
                    }

                    if dry_run:
                        existing_ids.add(pb_id)
                        existing_by_id[pb_id] = pb_obj
                        existing = list(existing_by_id.values())
                        (updated if action == "update" else created).append(pb_obj)
                        continue

                    self._write_local_mirror(pb_obj)
                    pushed_playbook = pb_obj
                    if (
                        policies.upload_enabled
                        and self.central_client is not None
                        and hasattr(self.central_client, "upsert_playbook")
                    ):
                        try:
                            res = self.central_client.upsert_playbook(pb_obj)
                            if isinstance(res, dict) and isinstance(res.get("playbook"), dict):
                                pushed_playbook = res["playbook"]
                        except Exception as exc:
                            errors.append(f"central_upsert_failed:{type(exc).__name__}:{exc}")

                    existing_ids.add(str(pushed_playbook.get("id") or pb_id))
                    existing.append(pushed_playbook)
                    (updated if action == "update" else created).append(pushed_playbook)
                    self.cursors.mark(
                        cursor_key,
                        mtime_ns=mtime_ns,
                        size_bytes=size_bytes,
                        action=action,
                        reason=reason,
                        playbook_id=str(pushed_playbook.get("id") or pb_id),
                    )

        return {
            "status": "partial" if errors else "ok",
            "route_scope": self.route_scope,
            "dry_run": dry_run,
            "scanned": len(transcripts),
            "llm_calls": llm_calls,
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
        }

    def check_anchor_health_for_workspace(
        self,
        workspace: WorkspaceRecord,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Throttled (6h) zero-LLM origin/HEAD anchor health check for project playbooks (S4)."""
        if not workspace.root_path:
            return {"status": "skipped", "reason": "workspace_root_missing"}
        ws_root = Path(workspace.root_path).expanduser().resolve()
        if not ws_root.is_dir():
            return {"status": "skipped", "reason": "workspace_dir_missing"}
        ws_key = str(ws_root).casefold()
        if not force and not self.anchor_throttle.should_run(
            ws_key, interval_seconds=ANCHOR_HEALTH_INTERVAL_SECONDS
        ):
            return {"status": "throttled", "workspace_id": workspace.workspace_id}

        project_id = self._resolve_project_id(workspace)
        if self.central_client is None or not hasattr(self.central_client, "list_playbooks"):
            return {"status": "skipped", "reason": "central_client_unavailable"}
        listed = self.central_client.list_playbooks(
            project_id=project_id,
            include_archived=False,
            include_body=False,
        )
        if not isinstance(listed, dict) or listed.get("status") != "ok":
            return {"status": "skipped", "reason": "playbooks_list_unavailable"}

        eval_res = evaluate_playbooks_anchor_health(ws_root, listed.get("playbooks") or [])
        if eval_res.get("status") != "ok":
            return eval_res
        self.anchor_throttle.mark_ran(ws_key)

        reports = eval_res.get("reports") or []
        if reports and hasattr(self.central_client, "report_playbook_anchor_health"):
            pushed = self.central_client.report_playbook_anchor_health(reports)
            return {**eval_res, "central": pushed}
        return eval_res

    def run_event(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None],
    ) -> dict[str, Any]:
        action_name = str(getattr(event, "action", "") or "")
        result = self.distill_workspace(
            identity,
            workspace,
            policies,
            min_sessions=MIN_BACKGROUND_BATCH_SESSIONS,
            execution_guard=execution_guard,
        )
        if (
            policies.route_enabled
            and policies.team_broker_enabled
            and action_name in {"service_reconcile", "workspace_opened", "explicit_refresh"}
        ):
            try:
                anchor_res = self.check_anchor_health_for_workspace(workspace, force=False)
                if anchor_res.get("status") == "ok":
                    result["anchor_health"] = {
                        "ref_name": anchor_res.get("ref_name", ""),
                        "missing_total": anchor_res.get("missing_total", 0),
                    }
            except Exception:
                pass
        return result


def check_playbook_local_availability(
    playbook: Mapping[str, Any],
    *,
    workspace_root: Path | None = None,
    user_home: Path | None = None,
) -> dict[str, Any]:
    """Zero-network 1ms local pre-check for Playbook skill/rule references.

    Never exposes absolute paths; returns only relative refs + abstract location
    tags so consuming Agents know what can be read locally vs read-through vs degraded.
    """

    home_dir = (user_home or Path.home()).expanduser().resolve()
    ws_dir = workspace_root.expanduser().resolve() if workspace_root is not None else None
    ws_parent = ws_dir.parent if ws_dir is not None else None

    raw_refs = [
        str(x).strip()
        for x in (playbook.get("skills_used") or [])
        if str(x).strip()
    ]
    available: list[dict[str, str]] = []
    missing: list[str] = []
    seen: set[str] = set()

    for raw_ref in raw_refs[:24]:
        rel = raw_ref.replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        key = rel.casefold()
        if not rel or key in seen:
            continue
        seen.add(key)

        # Reject absolute paths or traversal segments (allow explicit ~/ user-global refs)
        is_user_home_ref = rel.startswith("~/")
        check_rel = rel[2:].lstrip("/") if is_user_home_ref else rel
        parts = Path(check_rel).parts
        if not check_rel or Path(check_rel).is_absolute() or ".." in parts or ":" in check_rel:
            missing.append(raw_ref)
            continue

        location = ""
        if is_user_home_ref:
            if (home_dir / check_rel).exists():
                location = "user_global"
        elif ws_dir is not None and (ws_dir / check_rel).exists():
            location = "workspace"
        elif ws_parent is not None and (ws_parent / check_rel).exists():
            location = "sibling_repo"
        elif (home_dir / check_rel).exists():
            location = "user_global"

        if location:
            available.append({"ref": raw_ref, "location": location})
        else:
            missing.append(raw_ref)

    if not raw_refs:
        guidance = (
            "Run all workflow steps and commands locally on this machine "
            "(never remotely on the author's host)."
        )
    elif not missing:
        guidance = (
            "All referenced Skills/Rules exist locally on this machine. "
            "Read local copies directly and execute all steps locally in this workspace."
        )
    else:
        preview = ", ".join(missing[:4])
        if len(missing) > 4:
            preview += f" (+{len(missing) - 4} more)"
        guidance = (
            "Execute all commands locally on this machine (never remotely on the author's host). "
            f"Missing locally: {preview}. For repo Skills/Rules, try consult_context(domains=['project_rules']) "
            "to read the team-indexed copy read-only; for uninstalled global Skills/tools, follow the "
            "self-contained steps in this Playbook body directly or ask the user before installing."
        )

    return {
        "execution_boundary": "local_machine_only",
        "available_locally": available,
        "missing_locally": missing,
        "all_available_locally": len(missing) == 0,
        "ai_guidance": guidance,
    }


__all__ = [
    "PLAYBOOK_SUBSCRIPTIONS",
    "PlaybookCursorStore",
    "PlaybooksRouteEngine",
    "check_playbook_local_availability",
    "passes_fast_filter",
]
