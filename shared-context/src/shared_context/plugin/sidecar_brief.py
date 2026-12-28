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


def _collect_team_playbooks(
    sidecar: Any,
    *,
    workspace_path: str,
    topic: str,
) -> tuple[list[dict[str, Any]], str]:
    try:
        res = sidecar.search_playbooks(
            workspace_path=workspace_path,
            query=topic,
            limit=6,
            include_draft=True,
        )
    except Exception as exc:
        return [], f"playbooks_unavailable:{type(exc).__name__}"

    status = str(res.get("status") or "")
    if status not in {"ok", "partial"}:
        return [], str(res.get("reason") or status or "no_playbooks")

    raw_cards = res.get("results") or res.get("playbooks") or []
    if not isinstance(raw_cards, list):
        return [], ""

    playbooks: list[dict[str, Any]] = []
    for raw in raw_cards[:6]:
        if not isinstance(raw, Mapping):
            continue
        playbooks.append(
            {
                "id": str(raw.get("id") or ""),
                "owner_user_id": str(raw.get("owner_user_id") or ""),
                "owner_name": str(raw.get("owner_name") or ""),
                "owner_role": str(raw.get("owner_role") or ""),
                "kind": str(raw.get("kind") or "workflow"),
                "status": str(raw.get("status") or "draft"),
                "title": _trim(raw.get("title") or "", 120),
                "summary": _trim(raw.get("summary") or "", 240),
                "tools_used": list(raw.get("tools_used") or [])[:8],
                "skills_used": list(raw.get("skills_used") or [])[:8],
            }
        )
    return playbooks, ""


def _render_brief_markdown(
    *,
    topic: str,
    rules: list[dict[str, Any]],
    designs: list[dict[str, Any]],
    playbooks: list[dict[str, Any]],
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

    lines.append("## 3. 团队实战操作流与避坑经验 (Playbooks)")
    if playbooks:
        for pb in playbooks:
            author = pb["owner_name"] or pb["owner_user_id"]
            role = f"/{pb['owner_role']}" if pb["owner_role"] else ""
            state = "已确认" if pb["status"] == "confirmed" else "AI提炼待审"
            summary = f" — {pb['summary']}" if pb["summary"] else ""
            lines.append(f"- **[{pb['kind']}] {pb['title']}** ({author}{role} · {state} · `{pb['id']}`){summary}")
            if pb["skills_used"]:
                lines.append(f"  - 优先读取 Skill/规则: {', '.join(pb['skills_used'])}")
            if pb["tools_used"]:
                lines.append(f"  - 涉及工具链: {', '.join(pb['tools_used'])}")
    else:
        lines.append("- （暂无已授权匹配的团队实战流程）")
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
    """Compose a single-call Module Onboarding Brief from rules, designs, and team playbooks."""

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

    playbooks: list[dict[str, Any]] = []
    if include_methods:
        playbooks, pb_gap = _collect_team_playbooks(
            sidecar, workspace_path=workspace_path, topic=topic
        )
        if pb_gap:
            gaps.append(pb_gap)

    has_any = bool(rules or designs or playbooks)
    brief_markdown = _render_brief_markdown(
        topic=topic,
        rules=rules,
        designs=designs,
        playbooks=playbooks,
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
            "team_methods": len(playbooks),
            "playbooks": len(playbooks),
        },
        "rules": rules,
        "design_decisions": designs,
        "team_methods": playbooks,
        "playbooks": playbooks,
        "gaps": gaps,
        "brief_markdown": brief_markdown,
    }
