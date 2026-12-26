"""Project the authenticated Broker's bounded results into browser records."""

import re
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from .broker import Unavailable, key, project_key, workspace_hint
else:
    from broker import Unavailable, key, project_key, workspace_hint


STATUS = {
    "not_started": "待开始", "in_progress": "进行中", "blocked": "已阻塞",
    "ready_for_verification": "待验证", "verification_failed": "验证未通过", "done": "已完成",
}
SECTIONS = {
    "reproduction": "复现步骤", "actual_behavior": "实际表现", "expected_behavior": "预期表现",
    "impact": "影响", "checks_tried": "已排查", "baseline": "现状", "target_behavior": "优化目标",
    "preserve": "保留内容", "non_goals": "范围外", "comparison": "对比", "player_scenarios": "玩家场景",
    "player_flow": "流程", "states_and_rules": "状态和规则", "exceptions": "例外", "presentation": "表现",
    "content_and_configuration": "内容和配置", "phase_scope": "阶段范围", "test_hypothesis": "验证假设",
    "experiments": "实验", "results": "结果", "constraints": "限制条件", "risks": "风险",
}
MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".gif": "image/gif", ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".zip": "application/zip",
}


def authorized_projects(call):
    result = call("/projects/list", {})
    if result.get("status") != "ok":
        raise Unavailable("目前无法读取项目列表")
    return {project_key(row): row for row in result["projects"] if row.get("status") == "active"}


def inbox(call, projects):
    data = call("/web/inbox", {})
    if data.get("status") != "ok":
        raise Unavailable("收件箱暂不可用")
    result = {pid: [] for pid in projects}
    for item in data["items"]:
        matches = [pid for pid, record in projects.items() if item["workspace_id"] in record["workspace_ids"]]
        if len(matches) != 1:
            continue
        result[matches[0]].append({
            "id": item["handoff_id"], "revision": item["intent_revision"], "kind": "feedback",
            "owner": key(item["sender_user_id"]), "sender": item["sender_user_id"],
            "date": item["created_at"][:16].replace("T", " "), "title": item["title"],
            "intent_type": item["intent_type"],
            "collaboration_mode": item.get("collaboration_mode") or "handoff",
            "workspace_id": item.get("workspace_id") or "",
            "thread_id": item.get("thread_id") or item["handoff_id"],
            "text": item["next_action"], "source_format": "handoff",
            "next_action": item["next_action"], "context": "同步给我",
            "recipient_status": item.get("recipient_status") or "pending",
            "recipient_note": item.get("recipient_note") or "",
            "recipient_updated_at": item.get("recipient_updated_at") or "",
        })
    return result


def handoff(call, project, handoff_id):
    entry = call("/work-intents/read", {"handoff_id": handoff_id})
    if entry.get("status") != "ok" or entry["workspace_id"] not in project["workspace_ids"]:
        raise Unavailable("交接记录不可用")
    return entry["intent"]


def handoff_content(intent, prefix):
    sections = []
    def add(title, content):
        if content:
            sections.append([title, content])

    def evidence(rows):
        return "\n".join(item["text"] for item in rows)

    add("问题", intent["problem"])
    add("目标", intent["goal"])
    add("范围", intent.get("scope_summary"))
    for section in intent.get("sections", []):
        add(SECTIONS.get(section["kind"], "补充"), evidence(section["items"]))
    for name, title in (("confirmed_facts", "已确认"), ("demo_observations", "演示观察"),
                        ("inferences", "推断"), ("ai_hypotheses", "待验证假设")):
        add(title, evidence(intent.get(name, [])))
    add("技术边界", intent.get("technical_boundary"))
    add("待确认", "\n".join(intent.get("open_questions", [])))
    add("验收条件", "\n".join(intent.get("acceptance_criteria", [])))
    add("下一步", intent.get("next_action"))
    materials = []
    for item in intent.get("media", []):
        mime = MEDIA_TYPES.get(Path(item["file_name"]).suffix.lower())
        if mime:
            kind = "document" if mime == "application/zip" else mime.split("/")[0]
            materials.append({"kind": kind, "title": item["file_name"],
                              "url": prefix + item["media_id"]})
    for item in intent.get("external_links", []):
        address = urlsplit(item["url"])
        if address.scheme == "https" and address.hostname and address.username is None:
            materials.append({"kind": item["kind"], "title": item.get("title") or address.hostname,
                              "url": item["url"]})
    return {"format": "handoff", "materials": materials, "sections": sections}


def project_data(call, record, viewer, query=""):
    pid = project_key(record)
    items, references, warnings = {}, {}, []
    design_aliases = {}
    maintainer_ids = {entry["user_id"] for entry in record.get("maintainers", [])}
    is_project_maintainer = viewer in maintainer_ids
    roles = {entry["user_id"]: "项目维护者" for entry in record["maintainers"]}
    for owner in record["member_user_ids"]:
        roles.setdefault(owner, "项目成员")
    if record.get("created_by"):
        roles.setdefault(record["created_by"], "项目创建者")
    roles.setdefault(viewer, "当前访问者")

    def add(kind, title, owner, date, text, identifier, **extra):
        owner = owner or "未指定"
        roles.setdefault(owner, "相关成员")
        items[identifier] = dict(id=identifier, kind=kind, title=title, owner=owner,
                                 date=str(date or "")[:16].replace("T", " "), text=text or "", **extra)

    def request(route, body, label):
        try:
            result = call(route, body)
        except Unavailable as error:
            warnings.append(f"{label}：{error}")
            return {}
        if result.get("status") == "partial":
            warnings.append(f"{label}仅返回部分结果")
        elif result.get("reason") == "insufficient_owner_specific_evidence":
            return {}
        elif result.get("status") != "ok":
            warnings.append(f"{label}暂无可用结果")
            return {}
        return result

    workspaces = record["workspace_ids"]
    if not workspaces:
        warnings.append("项目尚未关联工作区")
    if len(workspaces) > 8:
        warnings.append("本次只查询前 8 个工作区")
    for workspace in workspaces[:8]:
        hint = workspace_hint(record, workspace)
        result = request("/web/resources", dict(scope="project", workspace=hint, query=query,
                                                limit=100, rerank="off"), "项目资料")
        if result.get("documents_truncated", result.get("truncated")):
            warnings.append("项目知识仅展示首批结果，可用中央搜索缩小范围")
        if result.get("designs_truncated", result.get("truncated")):
            warnings.append("设计演进仅展示首批结果，可用中央搜索缩小范围")
        for row in result.get("resources", []):
            selector = row.get("exact_selector") or {}
            plane = selector.get("plane")
            if plane not in {"generic", "artifact", "generated"}:
                continue
            metadata = row.get("source", {}).get("metadata", {})
            design = plane == "generated" or metadata.get("route_scope") == "design_thinking"
            identifier = key(pid, selector)
            resource_type = metadata.get("project_context_role") or row.get("resource_type")
            summary = row.get("summary") or row.get("content_index", {}).get("summary") or row.get("description")
            fb = row.get("feedback") if isinstance(row.get("feedback"), dict) else {}
            owner_uid = row.get("owner_user_id") or ""
            add("designs" if design else "docs", row["title"], owner_uid,
                row.get("updated_at"), summary, identifier, resource_type=resource_type,
                resource_id=str(row.get("resource_id") or ""),
                feedback={
                    "helpful": int(fb.get("helpful") or 0),
                    "outdated": int(fb.get("outdated") or 0),
                    "inaccurate": int(fb.get("inaccurate") or 0),
                    "archived": bool(fb.get("archived")),
                    "pinned": bool(fb.get("pinned")),
                    "viewer_vote": str(fb.get("viewer_vote") or ""),
                },
                can_curate=bool(is_project_maintainer or (owner_uid and owner_uid == viewer)),
                context=metadata.get("design_domain") or "项目资料", source_format="text")
            references[identifier] = (plane, selector, hint)
            if design:
                object_key = metadata.get("design_object_key")
                scope = selector.get("scope_ref")
                if object_key and scope and metadata.get("design_domain"):
                    items[identifier]["design_group"] = key(pid, scope, metadata["design_domain"], object_key)
                    aliases = metadata.get("object_aliases") or []
                    if isinstance(aliases, list):
                        design_aliases[identifier] = {
                            (scope, metadata["design_domain"], name.strip().casefold())
                            for name in aliases if isinstance(name, str) and len(name.strip()) >= 4
                        }
                if plane == "artifact":
                    items[identifier]["filename"] = Path(row.get("source", {}).get("path_display") or "").name
                documents = []
                for child in row.get("design_artifact_members", []):
                    if not child.get("title"):
                        continue
                    document = {"title": child["title"], "filename": Path(child.get("binding_display") or "").name}
                    child_selector = child.get("exact_selector") or {}
                    if plane == "artifact" and child_selector.get("plane") == "artifact":
                        document["text"] = child.get("summary", "")
                        if "full_text" in child.get("allowed_read_operations", []):
                            child_id = key(pid, identifier, child_selector)
                            document["id"] = child_id
                            references[child_id] = ("artifact", child_selector, hint)
                    elif plane == "generated" and all(child.get(field) for field in (
                        "canonical_resource_id", "canonical_view_id", "full_version_digest", "governed_scope_ref"
                    )):
                        child_id = key(pid, identifier, child["canonical_view_id"], child["full_version_digest"])
                        document["id"] = child_id
                        references[child_id] = ("design_member", selector, child)
                    elif plane != "generated":
                        continue
                    if document not in documents:
                        documents.append(document)
                items[identifier].update(documents=documents, snapshot=plane == "generated",
                                         documents_truncated=bool(row.get("design_artifact_members_truncated")))

    plans = {identifier: aliases for identifier, aliases in design_aliases.items()
             if not items[identifier]["snapshot"] and not items[identifier]["feedback"]["archived"]}
    plan_groups = {items[identifier]["design_group"] for identifier in plans}
    for identifier, aliases in design_aliases.items():
        item = items[identifier]
        if not item["snapshot"] or item["documents"] or item["design_group"] in plan_groups:
            continue
        matches = [plan for plan, names in plans.items() if aliases & names]
        if len(matches) == 1:
            item["related_plan_id"] = matches[0]

    if record["governance_state"] == "public":
        body = dict(project_id=record["project_id"], limit=20, query=query)
        for _ in range(5):
            work = request("/public-project-work/context", body, "工作进度")
            for row in work.get("relevant_work_items", []):
                if row["object_kind"] not in {"work_package", "feature"}:
                    continue
                compact = row["compact"]
                identifier = key(pid, row["exact_selector"])
                package = row["object_kind"] == "work_package"
                add("work", compact["title"], row["owner_user_id"], row["updated_at"], compact["summary"],
                    identifier, status=STATUS.get(row["status"], "未标注"), context="工作包" if package else "功能",
                    blocker=compact.get("current_blocker", ""), source_format="text" if package else "")
                if package:
                    references[identifier] = ("work", row["exact_selector"], None)
            cursor = work.get("page", {}).get("next_cursor")
            if not cursor:
                break
            body["cursor"] = cursor
        else:
            warnings.append("工作进度只展示前 100 条匹配结果")
    else:
        warnings.append("私有治理项目尚未启用公共任务")

    roster = [viewer, *(owner for owner in roles if owner != viewer and re.fullmatch(r"gz[0-9]{4,5}", owner))]
    for owner in roster[:12]:
        result = request("/user-handbook/search", {"query": {"owner_user_id": owner, "text": query},
                                                   "limit": 20}, "成员共享经验")
        if result.get("truncated") or len(result.get("results", [])) >= 20:
            warnings.append("成员共享经验每人最多展示 20 张，可用中央搜索缩小范围")
        for card in result.get("results", []):
            if (card.get("owner_user_id") != owner or card.get("maintenance_state") != "clean"
                    or card.get("lifecycle_status") != "active" or card.get("grant_state") != "active"
                    or not card.get("grant_id") or not card.get("scope_ref")):
                continue
            card_item_id = key(pid, card["canonical_resource_id"], card["resolved_revision"])
            add("methods", card["title"], owner, card.get("updated_at"), card["summary"],
                card_item_id,
                canonical_resource_id=str(card["canonical_resource_id"]),
                owner_user_id=owner,
                is_owner=(owner == viewer),
                confirmation_state=str(card.get("confirmation_state") or ""),
                context=card.get("work_domain") or "共享经验", resource_type=card["resource_type"],
                inferred=card.get("confirmation_state") != "owner_confirmed",
                advice=card.get("person_specific_delta", ""))
            references[card_item_id] = ("method", {
                "canonical_resource_id": str(card["canonical_resource_id"]), "owner_user_id": owner,
                "resolved_revision": card["resolved_revision"], "content_hash": card.get("content_hash", ""),
                "grant_id": card["grant_id"], "scope_ref": card["scope_ref"],
            }, None)
    if len(roster) > 12:
        warnings.append("成员共享经验仅查询本人及前 11 位项目相关成员")
    members = [dict(id=key(owner), user=owner, title=owner, role=role, kind="members", avatar=index % 8)
               for index, (owner, role) in enumerate(roles.items())]
    for row in items.values():
        row["owner"] = key(row["owner"])
    return dict(id=pid, name=record["display_name"], governance=record["governance_state"],
                warnings=list(dict.fromkeys(warnings)), members=members,
                items=sorted(items.values(), key=lambda row: row["date"], reverse=True)), references


def build_web_module_brief(data, topic=""):
    """Compose a Module Onboarding Brief directly from authorized project workspace data."""

    query = str(topic or "").strip().lower()
    items = data.get("items") or []

    def matches(item):
        if not query:
            return True
        hay = " ".join([
            str(item.get("title") or ""),
            str(item.get("text") or ""),
            str(item.get("context") or ""),
            str(item.get("blocker") or ""),
            str(item.get("advice") or ""),
        ]).lower()
        return query in hay

    def non_archived(item):
        fb = item.get("feedback") or {}
        return not fb.get("archived")

    rules = [item for item in items if item["kind"] == "docs" and non_archived(item) and matches(item)][:6]
    designs = [item for item in items if item["kind"] == "designs" and non_archived(item) and matches(item)][:6]
    work = [item for item in items if item["kind"] == "work" and matches(item)]
    blockers = [item for item in work if item.get("status") == "已阻塞" or item.get("blocker")][:6]
    verifications = [item for item in work if item.get("status") == "待验证"][:6]
    methods = [item for item in items if item["kind"] == "methods" and matches(item)][:6]

    heading = f"# 模块接手简报：{data['name']}" + (f" · {topic.strip()}" if query else "")
    lines = [heading, ""]
    lines.append("## 1. 核心规则与项目知识")
    if rules:
        for r in rules:
            lines.append(f"- **{r['title']}** — {r.get('text') or '（暂无摘要）'}")
    else:
        lines.append("- （暂无匹配规则/知识）")
    lines.append("")
    lines.append("## 2. 设计演进与决策")
    if designs:
        for d in designs:
            lines.append(f"- **{d['title']}** — {d.get('text') or '（暂无摘要）'}")
    else:
        lines.append("- （暂无匹配设计演进）")
    lines.append("")
    lines.append("## 3. 阻塞与待验收工作项")
    if blockers or verifications:
        for b in blockers:
            lines.append(f"- [阻塞] **{b['title']}**：{b.get('blocker') or b.get('text') or '已阻塞'}")
        for v in verifications:
            lines.append(f"- [待验证] **{v['title']}** — {v.get('text') or ''}")
    else:
        lines.append("- （暂无匹配阻塞或待验证项）")
    lines.append("")
    lines.append("## 4. 相关同事共享方法")
    if methods:
        for m in methods:
            lines.append(f"- **{m['title']}**（{m.get('owner_user_id') or ''}） — {m.get('text') or ''}")
    else:
        lines.append("- （暂无匹配共享方法）")

    return {
        "status": "ok",
        "project_name": data["name"],
        "topic": topic.strip(),
        "counts": {
            "rules": len(rules),
            "designs": len(designs),
            "blockers": len(blockers),
            "verifications": len(verifications),
            "methods": len(methods),
        },
        "rules": [{"id": r["id"], "title": r["title"], "summary": r.get("text", "")} for r in rules],
        "designs": [{"id": d["id"], "title": d["title"], "summary": d.get("text", "")} for d in designs],
        "blockers": [{"id": b["id"], "title": b["title"], "blocker": b.get("blocker") or b.get("text", "")} for b in blockers],
        "verifications": [{"id": v["id"], "title": v["title"], "summary": v.get("text", "")} for v in verifications],
        "methods": [{"id": m["id"], "title": m["title"], "owner": m.get("owner_user_id", ""), "summary": m.get("text", "")} for m in methods],
        "brief_markdown": "\n".join(lines),
    }
