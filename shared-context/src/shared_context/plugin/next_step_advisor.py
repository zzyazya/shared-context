"""Pure-local, zero-LLM attribution and contextual next-step advisor.

Produces two lightweight fields attached to MCP v2 consultation results:
1. ``attribution``: concise human-readable credit entries (no internal IDs),
   deduplicated per session so teammates see when shared-context helped without noise.
2. ``suggested_next_actions``: at most 2 high-signal follow-up suggestions
   (e.g. post-dev Review playbook, conflict pre-review, change-bundle handoff,
   or module onboarding brief), computed purely from local state (< 15ms).
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from ..contracts.playbooks import infer_playbook_lifecycle_stage, parse_markdown_document


MAX_ATTRIBUTION_ITEMS = 4
MAX_SUGGESTED_NEXT_ACTIONS = 2

_POST_EDIT_USES = frozenset({"implementation", "debug", "testing", "generation", "verification"})
_POST_EDIT_GOAL_RE = re.compile(
    r"(?i)(?:实现|开发|修改|修复|改动|写完|完成|重构|调整|优化|导表|配置|implement|fix|edit|refactor|finish|done|build)"
)
_CONFIG_OR_SHARED_EXTS = frozenset({".xlsx", ".xls", ".xlsm", ".csv", ".proto", ".idl", ".json"})


def _compact_author(name: str = "", role: str = "") -> str:
    clean_name = str(name or "").strip()
    clean_role = str(role or "").strip()
    if clean_name and clean_role:
        return f"{clean_name}（{clean_role}）"
    return clean_name or clean_role


def _domain_category_label(raw_domain: str) -> str:
    key = str(raw_domain or "").strip().casefold()
    if key in {"project_rules", "project_context", "project_docs", "artifact", "docs"}:
        return "项目规则"
    if key in {"design_history", "design_decision", "design_thinking", "design", "designs"}:
        return "设计演进"
    if key in {"team_methods", "playbook", "playbooks", "professional_lens", "methods"}:
        return "同事工作流"
    if key in {"conflict", "conflicts"}:
        return "冲突雷达"
    return "共享上下文"


def build_attribution_items(
    tool_name: str,
    result: Mapping[str, Any],
    *,
    already_cited: set[str] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Extract clean human-readable attribution entries (zero internal IDs)."""

    if not isinstance(result, Mapping):
        return [], []
    status = str(result.get("status") or "").strip().casefold()
    if status in {"error", "invalid_request", "forbidden", "empty", "not_found"}:
        return [], []

    cited = already_cited if already_cited is not None else set()
    items: list[dict[str, str]] = []
    new_keys: list[str] = []
    seen_local: set[str] = set()

    def _add(category: str, title: str, author: str = "", why: str = "") -> None:
        clean_title = " ".join(str(title or "").split()).strip()[:96]
        if not clean_title:
            return
        dedupe_key = f"{category}:{clean_title}".casefold()
        if dedupe_key in seen_local or dedupe_key in cited:
            return
        seen_local.add(dedupe_key)
        new_keys.append(dedupe_key)
        entry: dict[str, str] = {
            "category": category,
            "title": clean_title,
        }
        clean_author = str(author or "").strip()[:60]
        clean_why = " ".join(str(why or "").split()).strip()[:120]
        if clean_author:
            entry["author"] = clean_author
        if clean_why:
            entry["why"] = clean_why
        items.append(entry)

    # 1. v4 Team Playbooks
    for pb in result.get("team_playbooks") or ():
        if not isinstance(pb, Mapping):
            continue
        _add(
            "同事工作流",
            str(pb.get("title") or ""),
            _compact_author(str(pb.get("author") or ""), str(pb.get("author_role") or "")),
            str(pb.get("summary") or ""),
        )
        if len(items) >= MAX_ATTRIBUTION_ITEMS:
            return items, new_keys

    # 2. Direct Playbook read
    pb_obj = result.get("playbook")
    if isinstance(pb_obj, Mapping):
        _add(
            "同事工作流",
            str(pb_obj.get("title") or result.get("title") or ""),
            _compact_author(str(pb_obj.get("owner_name") or ""), str(pb_obj.get("owner_role") or "")),
            str(pb_obj.get("summary") or ""),
        )

    # 3. Assist consumption envelopes (project_rules / design_history)
    envelopes = result.get("consumption_envelopes")
    if isinstance(envelopes, list):
        for env in envelopes:
            if not isinstance(env, Mapping):
                continue
            domain_label = _domain_category_label(
                str(env.get("authority_domain") or env.get("domain") or "")
            )
            sources = env.get("sources") or env.get("items") or env.get("evidence_bindings") or []
            if isinstance(sources, list):
                for src in sources:
                    if not isinstance(src, Mapping):
                        continue
                    title = str(
                        src.get("title")
                        or src.get("display_title")
                        or src.get("subject_title")
                        or src.get("path_display")
                        or ""
                    )
                    author = _compact_author(
                        str(src.get("owner_display_name") or src.get("owner_name") or ""),
                        str(src.get("owner_role") or ""),
                    )
                    why = str(src.get("summary") or src.get("why_relevant") or "")
                    _add(domain_label, title, author, why)
                    if len(items) >= MAX_ATTRIBUTION_ITEMS:
                        return items, new_keys

    # 4. Read-only recommendations fallback
    recs = result.get("recommendations")
    if isinstance(recs, list):
        for rec in recs:
            if not isinstance(rec, Mapping):
                continue
            _add(
                _domain_category_label(str(rec.get("route_scope") or rec.get("resource_type") or "")),
                str(rec.get("title") or ""),
                _compact_author(str(rec.get("owner_display_name") or rec.get("owner_name") or "")),
                str(rec.get("summary") or ""),
            )
            if len(items) >= MAX_ATTRIBUTION_ITEMS:
                return items, new_keys

    # 5. Direct read_context resource
    if tool_name == "read_context" and not items:
        title = str(result.get("title") or result.get("display_title") or "")
        if not title and isinstance(result.get("manifest"), Mapping):
            title = str(result["manifest"].get("title") or "")
        if title:
            _add(
                _domain_category_label(str(result.get("route_scope") or result.get("resource_type") or "")),
                title,
                "",
                str(result.get("summary") or ""),
            )

    # 6. Module Onboarding Brief
    if tool_name == "get_module_brief" and not items:
        topic = str(result.get("module_or_topic") or result.get("topic") or "").strip()
        sections = result.get("sections") if isinstance(result.get("sections"), Mapping) else {}
        non_empty = sum(1 for v in sections.values() if v) if sections else 0
        if topic and (non_empty > 0 or result.get("brief_markdown")):
            _add("共享上下文", f"《{topic}》模块接手简报", "", "已聚合团队规则、设计演进与同事工作流")

    # 7. Conflict Pre-Review (only when actual peer overlaps were found)
    if tool_name == "review_conflicts" and not items:
        overlaps = result.get("overlaps") or result.get("peer_overlaps") or result.get("peers") or []
        if isinstance(overlaps, list) and overlaps:
            _add(
                "冲突雷达",
                f"检测到 {len(overlaps)} 处同事并发改动重叠",
                "",
                "提前识别多人同改文件与配置表风险",
            )

    return items[:MAX_ATTRIBUTION_ITEMS], new_keys


def _scan_local_post_dev_playbooks(
    sidecar: Any,
    *,
    owner_user_id: str,
    modules: Sequence[str] = (),
    files: Sequence[str] = (),
    goal: str = "",
) -> list[dict[str, Any]]:
    """Fast local-only scan of mirrored playbooks (<home>/playbooks) for post-edit stages."""

    paths = getattr(sidecar, "paths", None)
    if paths is None:
        return []
    mirror_root = Path(paths.root) / "playbooks"
    if not mirror_root.is_dir():
        return []

    hints = {
        tok.casefold()
        for raw in [*modules, *files, goal]
        for tok in re.findall(r"[0-9A-Za-z_\u4e00-\u9fff]{2,}", str(raw or ""))
    }
    matches: list[tuple[int, dict[str, Any]]] = []
    scanned = 0
    for md_file in mirror_root.rglob("*.md"):
        scanned += 1
        if scanned > 60:
            break
        try:
            raw_text = md_file.read_text(encoding="utf-8", errors="replace")
            fm, body = parse_markdown_document(raw_text)
        except OSError:
            continue
        if str(fm.get("status") or "draft").casefold() == "archived":
            continue
        stage = infer_playbook_lifecycle_stage(
            title=str(fm.get("title") or ""),
            summary=str(fm.get("summary") or ""),
            triggers=list(fm.get("triggers") or []),
            body=body,
            explicit=fm.get("lifecycle_stage", ""),
        )
        if stage not in {"after_edit", "before_commit"}:
            continue
        pb_owner = str(fm.get("owner_user_id") or "").strip()
        pb_status = str(fm.get("status") or "draft").casefold()
        score = 0
        if owner_user_id and pb_owner == owner_user_id:
            score += 40
        if pb_status == "confirmed":
            score += 20
        hay = " ".join(
            [
                str(fm.get("title") or ""),
                str(fm.get("summary") or ""),
                " ".join(str(x) for x in (fm.get("triggers") or [])),
                " ".join(str(x) for x in (fm.get("touched_patterns") or [])),
            ]
        ).casefold()
        overlap = sum(1 for tok in hints if tok in hay)
        score += min(30, overlap * 5)
        matches.append(
            (
                score,
                {
                    "playbook_id": str(fm.get("id") or ""),
                    "title": str(fm.get("title") or ""),
                    "author": _compact_author(
                        str(fm.get("owner_name") or ""),
                        str(fm.get("owner_role") or ""),
                    ),
                    "owner_user_id": pb_owner,
                    "lifecycle_stage": stage,
                },
            )
        )
    matches.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _score, item in matches[:3]]


def _cached_conflict_overlap_hint(sidecar: Any, workspace_path: str) -> dict[str, Any] | None:
    """Inspect only in-memory/local conflict cache (zero blocking network calls)."""

    coordinator = getattr(sidecar, "conflicts", None) or getattr(sidecar, "conflict_coordinator", None)
    if coordinator is None:
        return None
    # Check optional in-memory last check cache if present
    for attr in ("last_check_result", "_last_check_result"):
        cached = getattr(coordinator, attr, None)
        if isinstance(cached, Mapping):
            overlaps = cached.get("overlaps") or cached.get("peer_overlaps") or []
            if isinstance(overlaps, list) and overlaps:
                return {"overlap_count": len(overlaps)}
    # Check fast local dirty file count from scanner cache if available
    scanner = getattr(coordinator, "scanner", None)
    if scanner is not None:
        cache = getattr(scanner, "_last_snapshot_by_repo", None)
        if isinstance(cache, Mapping):
            resolved = str(Path(workspace_path or ".").resolve()).casefold()
            for repo_root, snap in cache.items():
                if str(repo_root).casefold() == resolved and isinstance(snap, Mapping):
                    files = snap.get("active_files") or []
                    if isinstance(files, list) and len(files) >= 2:
                        return {"local_dirty_count": len(files)}
    return None


def build_suggested_next_actions(
    sidecar: Any,
    *,
    tool_name: str,
    result: Mapping[str, Any],
    workspace_path: str = ".",
    goal: str = "",
    output_use: str = "explanation",
    modules: Sequence[str] = (),
    files: Sequence[str] = (),
) -> list[dict[str, str]]:
    """Return at most 2 concise, high-signal contextual next steps (0 LLM, <15ms)."""

    suggestions: list[dict[str, str]] = []
    seen_ids: set[str] = set()

    def _push(action_id: str, label: str, trigger_hint: str) -> None:
        if action_id in seen_ids or len(suggestions) >= MAX_SUGGESTED_NEXT_ACTIONS:
            return
        seen_ids.add(action_id)
        suggestions.append(
            {
                "id": action_id,
                "label": label[:110],
                "trigger_hint": trigger_hint[:140],
            }
        )

    # 1. Workspace not enabled yet -> offer one-line enablement
    if (
        result.get("workspace_enabled") is False
        or str(result.get("reason") or "") == "assist_workspace_not_enabled"
    ):
        _push(
            "enable_workspace",
            "共享当前项目，自动接入团队规则与工作流",
            "shared_context_setup(action='enable_workspace', confirmed_by_user=True)",
        )
        return suggestions

    identity = None
    try:
        identity = sidecar.state.get_identity()
    except Exception:
        identity = None
    owner_uid = str(getattr(identity, "user_id", "") or "")

    is_edit_flow = (
        str(output_use or "").casefold() in _POST_EDIT_USES
        or bool(files)
        or bool(_POST_EDIT_GOAL_RE.search(str(goal or "")))
    )

    # 2. Post-dev workflow relay (match personal or team after_edit / before_commit playbook)
    if is_edit_flow:
        post_candidates: list[dict[str, Any]] = []
        seen_pb_ids: set[str] = set()
        # Prefer the user's own mirrored post-dev Review/verification playbooks first
        for local_pb in _scan_local_post_dev_playbooks(
            sidecar,
            owner_user_id=owner_uid,
            modules=modules,
            files=files,
            goal=goal,
        ):
            pid = str(local_pb.get("playbook_id") or "")
            if pid and pid in seen_pb_ids:
                continue
            if pid:
                seen_pb_ids.add(pid)
            post_candidates.append(local_pb)
        for pb in result.get("team_playbooks") or ():
            if not isinstance(pb, Mapping):
                continue
            pid = str(pb.get("playbook_id") or pb.get("id") or "")
            if pid and pid in seen_pb_ids:
                continue
            stage = infer_playbook_lifecycle_stage(
                title=str(pb.get("title") or ""),
                summary=str(pb.get("summary") or ""),
                explicit=pb.get("lifecycle_stage", ""),
            )
            if stage in {"after_edit", "before_commit"}:
                if pid:
                    seen_pb_ids.add(pid)
                post_candidates.append(
                    {
                        "playbook_id": pid,
                        "title": str(pb.get("title") or ""),
                        "author": _compact_author(
                            str(pb.get("author") or ""), str(pb.get("author_role") or "")
                        ),
                        "owner_user_id": str(pb.get("author_id") or pb.get("owner_user_id") or ""),
                    }
                )
        # Prioritize owner's own post-dev workflow above teammates' workflows
        post_candidates.sort(
            key=lambda item: (0 if (owner_uid and item.get("owner_user_id") == owner_uid) else 1)
        )
        if post_candidates:
            top = post_candidates[0]
            pb_title = top.get("title") or "收尾 Review 工作流"
            is_mine = bool(owner_uid and top.get("owner_user_id") == owner_uid)
            owner_prefix = "按你的" if is_mine else (f"按 {top['author']} 的" if top.get("author") else "按团队的")
            pb_id = top.get("playbook_id") or ""
            _push(
                "run_post_dev_playbook",
                f"{owner_prefix}《{pb_title}》执行收尾检查",
                f"read_context(resource_id='{pb_id}', operation='full_text')" if pb_id else f"consult_context(goal='{pb_title}', domains=['team_methods'])",
            )

    # 3. Conflict radar suggestion (from cached overlap or multi-file edit flow)
    if tool_name != "review_conflicts" and is_edit_flow:
        conflict_hint = _cached_conflict_overlap_hint(sidecar, workspace_path)
        if conflict_hint and conflict_hint.get("overlap_count"):
            _push(
                "review_conflicts",
                f"跑一次提前冲突预审（检测到 {conflict_hint['overlap_count']} 处同事重叠改动）",
                "review_conflicts(action='review')",
            )
        elif (conflict_hint and conflict_hint.get("local_dirty_count", 0) >= 2) or len(files or ()) >= 2:
            _push(
                "check_conflicts",
                "检查本次改动是否与同事正在修改的代码/配置表撞车",
                "review_conflicts(action='check')",
            )

    # 4. Cross-role change bundle handoff (when touching config/Excel or finishing conflict-free edits)
    if tool_name in {"consult_context", "review_conflicts"} and is_edit_flow:
        touched_config = any(
            Path(str(f)).suffix.casefold() in _CONFIG_OR_SHARED_EXTS for f in (files or ())
        )
        if touched_config or tool_name == "review_conflicts":
            _push(
                "handoff_change_bundle",
                "把本次未提交改动打包成变更包交接给相关同事审阅",
                "handoff_work_intent(action='handoff', include_local_changes='auto')",
            )

    # 5. Onboarding brief suggestion (when exploring a named module)
    if tool_name == "consult_context" and not is_edit_flow:
        target_mod = next((str(m).strip() for m in (modules or ()) if str(m).strip()), "")
        if target_mod:
            _push(
                "get_module_brief",
                f"一键生成《{target_mod}》模块的接手简报",
                f"get_module_brief(module_or_topic='{target_mod}')",
            )

    return suggestions[:MAX_SUGGESTED_NEXT_ACTIONS]
