from __future__ import annotations

from typing import Any, Mapping


_DESIGN_KINDS = frozenset(
    {
        "design",
        "design_note",
        "design_decision",
        "design_thinking",
        "canonical_design",
        "project_design",
        "design_evolution",
    }
)
_RULE_KINDS = frozenset(
    {
        "rule",
        "rules",
        "skill",
        "workflow",
        "workspace_rule",
        "team_rule",
        "project_rule",
        "project_rules",
        "project_context",
        "project_artifact",
        "guide",
        "convention",
    }
)


def _trim(text: Any, limit: int = 240) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: max(1, limit - 1)].rstrip() + "…"


def _classify_resource(item: Mapping[str, Any]) -> str:
    kind = str(
        item.get("resource_type")
        or item.get("kind")
        or item.get("source_route")
        or item.get("category")
        or ""
    ).strip().lower()
    rid = str(item.get("resource_id") or "").lower()
    if any(token in kind for token in ("design", "decision")) or "design" in rid:
        return "design"
    if kind in _DESIGN_KINDS:
        return "design"
    if kind in _RULE_KINDS or any(
        token in kind for token in ("rule", "skill", "workflow", "artifact", "guide")
    ):
        return "rule"
    return "rule"


def _compact_resource_entry(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "resource_id": str(item.get("resource_id") or ""),
        "title": _trim(item.get("title") or item.get("display_name") or item.get("resource_id"), 120),
        "resource_type": str(item.get("resource_type") or item.get("kind") or ""),
        "summary": _trim(item.get("summary") or item.get("excerpt") or item.get("why_relevant") or "", 260),
        "score": round(float(item.get("score") or 0.0), 4),
        **({"exact_selector": item["exact_selector"]} if isinstance(item.get("exact_selector"), Mapping) else {}),
    }


def _collect_recommendations(
    sidecar: Any,
    *,
    workspace_path: str,
    topic: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    rules: list[dict[str, Any]] = []
    designs: list[dict[str, Any]] = []
    note = ""
    try:
        rec = sidecar.recommend_context_resources_for_assist(
            query=topic,
            scope="all",
            workspace_path=workspace_path,
            limit=14,
        )
    except Exception as exc:
        return [], [], f"recommend_unavailable:{type(exc).__name__}"

    status = str(rec.get("status") or "")
    if status not in {"ok", "partial"}:
        note = str(rec.get("reason") or status or "no_recommendations")
    candidates = rec.get("recommendations") or rec.get("items") or rec.get("resources") or []
    if not isinstance(candidates, list):
        candidates = []

    seen: set[str] = set()
    for raw in candidates:
        if not isinstance(raw, Mapping):
            continue
        rid = str(raw.get("resource_id") or "")
        if rid and rid in seen:
            continue
        if rid:
            seen.add(rid)
        entry = _compact_resource_entry(raw)
        if _classify_resource(raw) == "design":
            if len(designs) < 5:
                designs.append(entry)
        else:
            if len(rules) < 5:
                rules.append(entry)
    return rules, designs, note


def _collect_work_progress(
    sidecar: Any,
    *,
    workspace_path: str,
    topic: str,
) -> tuple[dict[str, Any], str]:
    empty: dict[str, Any] = {
        "project_id": "",
        "active_items": [],
        "blockers": [],
        "pending_verifications": [],
    }
    try:
        work = sidecar.get_public_project_work_context(
            workspace_path,
            query=topic or None,
            limit=12,
        )
    except Exception as exc:
        return empty, f"work_progress_unavailable:{type(exc).__name__}"

    status = str(work.get("status") or "")
    if status not in {"ok", "partial"}:
        return empty, str(work.get("reason") or status or "work_progress_unavailable")

    project = work.get("project") if isinstance(work.get("project"), Mapping) else {}
    project_id = str(project.get("project_id") or work.get("project_id") or "")
    items = work.get("relevant_work_items") or work.get("items") or []
    if not isinstance(items, list):
        items = []

    active_items: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    pending_verifications: list[dict[str, Any]] = []
    for raw in items[:12]:
        if not isinstance(raw, Mapping):
            continue
        title = _trim(raw.get("title") or raw.get("name") or raw.get("object_id") or "", 120)
        obj_kind = str(raw.get("object_kind") or raw.get("kind") or "work_item")
        obj_id = str(raw.get("object_id") or raw.get("id") or "")
        state = str(
            raw.get("effective_state")
            or raw.get("lifecycle_status")
            or raw.get("status")
            or ""
        )
        summary = _trim(raw.get("summary") or raw.get("progress_summary") or "", 200)
        item_entry = {
            "object_kind": obj_kind,
            "object_id": obj_id,
            "title": title,
            "state": state,
            "summary": summary,
        }
        active_items.append(item_entry)

        reported_blockers = raw.get("reported_blockers") or raw.get("blockers") or []
        if isinstance(reported_blockers, list) and reported_blockers:
            for blocker in reported_blockers[:3]:
                blockers.append(
                    {
                        "title": title,
                        "object_id": obj_id,
                        "blocker": _trim(blocker, 180),
                    }
                )
        elif "block" in state.lower():
            blockers.append({"title": title, "object_id": obj_id, "blocker": state})

        verification_state = str(raw.get("verification_state") or raw.get("verification_status") or "").lower()
        if verification_state in {"pending", "needed", "unverified", "partial"} or "verify" in state.lower():
            pending_verifications.append(
                {"title": title, "object_id": obj_id, "verification_state": verification_state or state}
            )

    return (
        {
            "project_id": project_id,
            "active_items": active_items[:8],
            "blockers": blockers[:6],
            "pending_verifications": pending_verifications[:6],
        },
        "",
    )


def _collect_team_methods(
    sidecar: Any,
    *,
    topic: str,
) -> tuple[list[dict[str, Any]], str]:
    try:
        res = sidecar.search_user_handbook(
            owner_user_id="",
            text=topic or "方法",
            limit=5,
        )
    except Exception as exc:
        return [], f"methods_unavailable:{type(exc).__name__}"

    status = str(res.get("status") or "")
    if status not in {"ok", "partial"}:
        return [], str(res.get("reason") or status or "no_methods")

    raw_cards = res.get("cards") or res.get("items") or res.get("results") or []
    if not isinstance(raw_cards, list):
        return [], ""

    methods: list[dict[str, Any]] = []
    for raw in raw_cards[:5]:
        if not isinstance(raw, Mapping):
            continue
        methods.append(
            {
                "card_id": str(raw.get("card_id") or raw.get("canonical_resource_id") or raw.get("resource_id") or ""),
                "owner_user_id": str(raw.get("owner_user_id") or ""),
                "title": _trim(raw.get("title") or raw.get("display_name") or "", 120),
                "resource_type": str(raw.get("resource_type") or ""),
                "summary": _trim(raw.get("summary") or raw.get("short_summary") or "", 220),
            }
        )
    return methods, ""


def _render_brief_markdown(
    *,
    topic: str,
    rules: list[dict[str, Any]],
    designs: list[dict[str, Any]],
    work_progress: Mapping[str, Any],
    team_methods: list[dict[str, Any]],
    gaps: list[str],
    max_tokens: int,
) -> str:
    heading = f"# 模块接手简报：{topic}" if topic else "# 当前工作区接手简报"
    lines: list[str] = [heading, ""]

    lines.append("## 1. 核心规则与规范")
    if rules:
        for item in rules:
            summary = f" — {item['summary']}" if item["summary"] else ""
            lines.append(f"- **{item['title']}** (`{item['resource_id']}`){summary}")
    else:
        lines.append("- （暂无已授权匹配规则/规范）")
    lines.append("")

    lines.append("## 2. 设计演进与关键决策")
    if designs:
        for item in designs:
            summary = f" — {item['summary']}" if item["summary"] else ""
            lines.append(f"- **{item['title']}** (`{item['resource_id']}`){summary}")
    else:
        lines.append("- （暂无已授权匹配设计记录）")
    lines.append("")

    lines.append("## 3. 项目进展、阻塞与待验收")
    active = work_progress.get("active_items") or []
    blockers = work_progress.get("blockers") or []
    verifications = work_progress.get("pending_verifications") or []
    if active or blockers or verifications:
        if blockers:
            lines.append("- **当前阻塞**：")
            for b in blockers:
                lines.append(f"  - {b['title']}: {b['blocker']}")
        if verifications:
            lines.append("- **待验收项**：")
            for v in verifications:
                lines.append(f"  - {v['title']} ({v['verification_state']})")
        if active:
            lines.append("- **相关工作项**：")
            for item in active[:6]:
                detail = f" — {item['summary']}" if item["summary"] else ""
                lines.append(f"  - [{item['state'] or item['object_kind']}] {item['title']}{detail}")
    else:
        lines.append("- （暂无已授权匹配项目进展）")
    lines.append("")

    if team_methods:
        lines.append("## 4. 相关同事共享方法")
        for m in team_methods:
            owner = f" ({m['owner_user_id']})" if m["owner_user_id"] else ""
            summary = f" — {m['summary']}" if m["summary"] else ""
            lines.append(f"- **{m['title']}**{owner}{summary}")
        lines.append("")

    if gaps:
        lines.append("## 数据边界提示")
        lines.append("- 部分通道未返回数据：" + ", ".join(gaps))

    rendered = "\n".join(lines).strip()
    max_chars = max(600, int(max_tokens) * 3)
    if len(rendered) > max_chars:
        rendered = rendered[: max_chars - 24].rstrip() + "\n\n…（已按 token 预算截断）"
    return rendered


def build_module_onboarding_brief(
    sidecar: Any,
    *,
    workspace_path: str = ".",
    module_or_topic: str = "",
    include_methods: bool = True,
    max_tokens: int = 3000,
) -> dict[str, Any]:
    """Compose a single-call Module Onboarding Brief from all four governed routes."""

    topic = str(module_or_topic or "").strip()
    identity = sidecar.state.get_identity()
    if identity is None:
        return {
            "status": "identity_required",
            "reason": "shared_context_identity_required",
            "topic": topic,
            "brief_markdown": "尚未配置 shared-context 成员身份，请先调用 shared_context_setup(action='setup_identity')。",
        }

    gaps: list[str] = []
    rules, designs, rec_gap = _collect_recommendations(
        sidecar,
        workspace_path=workspace_path,
        topic=topic,
    )
    if rec_gap:
        gaps.append(rec_gap)

    work_progress, work_gap = _collect_work_progress(
        sidecar,
        workspace_path=workspace_path,
        topic=topic,
    )
    if work_gap:
        gaps.append(work_gap)

    team_methods: list[dict[str, Any]] = []
    if include_methods:
        team_methods, method_gap = _collect_team_methods(sidecar, topic=topic)
        if method_gap:
            gaps.append(method_gap)

    has_any = bool(
        rules
        or designs
        or work_progress.get("active_items")
        or work_progress.get("blockers")
        or team_methods
    )
    brief_markdown = _render_brief_markdown(
        topic=topic,
        rules=rules,
        designs=designs,
        work_progress=work_progress,
        team_methods=team_methods,
        gaps=gaps,
        max_tokens=max_tokens,
    )
    return {
        "status": "ok" if has_any else "empty",
        "topic": topic,
        "workspace_path": workspace_path,
        "counts": {
            "rules": len(rules),
            "design_decisions": len(designs),
            "work_items": len(work_progress.get("active_items") or []),
            "blockers": len(work_progress.get("blockers") or []),
            "team_methods": len(team_methods),
        },
        "rules": rules,
        "design_decisions": designs,
        "work_progress": work_progress,
        "team_methods": team_methods,
        "gaps": gaps,
        "brief_markdown": brief_markdown,
    }
