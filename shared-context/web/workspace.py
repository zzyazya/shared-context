"""Project the authenticated Broker's bounded results into browser records."""

from pathlib import Path
from urllib.parse import urlsplit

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
            "intent_type": item["intent_type"], "text": item["next_action"], "source_format": "handoff",
            "next_action": item["next_action"], "context": "同步给我",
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
            materials.append({"kind": mime.split("/")[0], "title": item["file_name"],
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
    roles = {entry["user_id"]: "项目维护者" for entry in record["maintainers"]}
    for owner in record["member_user_ids"]:
        roles.setdefault(owner, "项目成员")
    if record.get("created_by"):
        roles.setdefault(record["created_by"], "项目创建者")
    roster = list(roles)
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
        if result.get("truncated") or len(result.get("resources", [])) >= 100:
            warnings.append("资料仅展示首批结果，可用中央搜索缩小范围")
        for row in result.get("resources", []):
            selector = row.get("exact_selector") or {}
            plane = selector.get("plane")
            if plane not in {"generic", "artifact", "generated"}:
                continue
            metadata = row.get("source", {}).get("metadata", {})
            design = plane == "generated" or metadata.get("route_scope") == "design_thinking"
            identifier = key(pid, selector)
            resource_type = metadata.get("project_context_role") or row.get("resource_type")
            summary = row.get("content_index", {}).get("summary") or row.get("description")
            add("designs" if design else "docs", row["title"], row.get("owner_user_id"),
                row.get("updated_at"), summary, identifier, resource_type=resource_type,
                context=metadata.get("design_domain") or "项目资料", source_format="text")
            references[identifier] = (plane, selector, hint)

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

    for owner in roster[:12]:
        result = request("/user-handbook/search", {"query": {"owner_user_id": owner, "text": query},
                                                   "limit": 12}, "成员共享经验")
        for card in result.get("results", []):
            if card.get("owner_user_id") != owner or card.get("maintenance_state") != "clean":
                continue
            add("methods", card["title"], owner, card.get("updated_at"), card["summary"],
                key(pid, card["canonical_resource_id"], card["resolved_revision"]),
                context=card.get("work_domain") or "共享经验", resource_type=card["resource_type"],
                inferred=card.get("confirmation_state") != "owner_confirmed",
                advice=card.get("person_specific_delta", ""))
    if len(roster) > 12:
        warnings.append("共享经验仅查询前 12 位项目成员")
    members = [dict(id=key(owner), user=owner, title=owner, role=role, kind="members", avatar=index % 8)
               for index, (owner, role) in enumerate(roles.items())]
    for row in items.values():
        row["owner"] = key(row["owner"])
    return dict(id=pid, name=record["display_name"], governance=record["governance_state"],
                warnings=list(dict.fromkeys(warnings)), members=members,
                items=sorted(items.values(), key=lambda row: row["date"], reverse=True)), references
