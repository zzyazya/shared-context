"""Pure projection helpers for the Desktop Workbench Control API.

Transforms authenticated Broker responses and extracted change bundles into
structured UI view-models without importing ``central`` or ``web``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import secrets
from typing import Any, Callable
from urllib.parse import urlsplit


class ProjectionUnavailable(RuntimeError):
    """Raised when a projected upstream resource or view is currently unavailable."""


WORK_STATUS_LABELS: dict[str, str] = {
    "not_started": "待开始",
    "in_progress": "进行中",
    "blocked": "已阻塞",
    "ready_for_verification": "待验证",
    "verification_failed": "验证未通过",
    "done": "已完成",
}

HANDOFF_SECTION_LABELS: dict[str, str] = {
    "reproduction": "复现步骤",
    "actual_behavior": "实际表现",
    "expected_behavior": "预期表现",
    "impact": "影响",
    "checks_tried": "已排查",
    "baseline": "现状",
    "target_behavior": "优化目标",
    "preserve": "保留内容",
    "non_goals": "范围外",
    "comparison": "对比",
    "player_scenarios": "玩家场景",
    "player_flow": "流程",
    "states_and_rules": "状态和规则",
    "exceptions": "例外",
    "presentation": "表现",
    "content_and_configuration": "内容和配置",
    "phase_scope": "阶段范围",
    "test_hypothesis": "验证假设",
    "experiments": "实验",
    "results": "结果",
    "constraints": "限制条件",
    "risks": "风险",
}

MEDIA_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".zip": "application/zip",
}

BrokerCall = Callable[[str, dict[str, Any]], dict[str, Any]]


def stable_key(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]


def project_key(project: dict[str, Any]) -> str:
    return stable_key("project", project["project_id"])


def workspace_hint(project: dict[str, Any], workspace_id: str) -> dict[str, str]:
    return {
        "workspace_id": workspace_id,
        "display_name": str(project.get("display_name") or ""),
        "root_path": "",
    }


def list_authorized_projects(call: BrokerCall) -> dict[str, dict[str, Any]]:
    result = call("/projects/list", {})
    if result.get("status") != "ok":
        raise ProjectionUnavailable("目前无法读取项目列表")
    return {
        project_key(row): row
        for row in result.get("projects", [])
        if isinstance(row, dict) and row.get("status") == "active"
    }


def project_inbox(
    call: BrokerCall,
    projects: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    data = call("/web/inbox", {})
    if data.get("status") != "ok":
        raise ProjectionUnavailable("收件箱暂不可用")
    by_project: dict[str, list[dict[str, Any]]] = {pid: [] for pid in projects}
    flat_items: list[dict[str, Any]] = []
    for item in data.get("items", []):
        if not isinstance(item, dict):
            continue
        workspace_id = str(item.get("workspace_id") or "")
        matches = [
            pid
            for pid, record in projects.items()
            if workspace_id in (record.get("workspace_ids") or [])
        ]
        matched_pid = matches[0] if len(matches) == 1 else ""
        matched_name = str(projects[matched_pid]["display_name"]) if matched_pid else workspace_id
        projected = {
            "id": str(item.get("handoff_id") or ""),
            "handoff_id": str(item.get("handoff_id") or ""),
            "revision": int(item.get("intent_revision") or 1),
            "kind": "feedback",
            "owner": stable_key(str(item.get("sender_user_id") or "")),
            "sender": str(item.get("sender_user_id") or ""),
            "sender_display_name": str(item.get("sender_display_name") or ""),
            "date": str(item.get("created_at") or "")[:16].replace("T", " "),
            "created_at": str(item.get("created_at") or ""),
            "title": str(item.get("title") or ""),
            "intent_type": str(item.get("intent_type") or "general_intent"),
            "collaboration_mode": str(item.get("collaboration_mode") or "handoff"),
            "workspace_id": workspace_id,
            "project_id": matched_pid,
            "project_name": matched_name,
            "thread_id": str(item.get("thread_id") or item.get("handoff_id") or ""),
            "text": str(item.get("next_action") or ""),
            "source_format": "handoff",
            "next_action": str(item.get("next_action") or ""),
            "context": "同步给我",
            "recipient_status": str(item.get("recipient_status") or "pending"),
            "recipient_note": str(item.get("recipient_note") or ""),
            "recipient_updated_at": str(item.get("recipient_updated_at") or ""),
            "has_change_bundle": bool(item.get("change_bundle") or item.get("has_change_bundle")),
            **({"change_bundle": item["change_bundle"]} if isinstance(item.get("change_bundle"), dict) else {}),
        }
        flat_items.append(projected)
        if matched_pid:
            by_project[matched_pid].append(projected)
    return {
        "items": flat_items,
        "by_project": by_project,
    }


def project_handoff_content(
    intent: dict[str, Any],
    media_url_builder: Callable[[dict[str, Any]], str],
) -> dict[str, Any]:
    sections: list[dict[str, str]] = []

    def add(title: str, content: Any) -> None:
        text = str(content or "").strip()
        if text:
            sections.append({"title": title, "content": text})

    def evidence(rows: Any) -> str:
        if not isinstance(rows, list):
            return ""
        return "\n".join(str(item.get("text") or "") for item in rows if isinstance(item, dict) and item.get("text"))

    add("问题", intent.get("problem"))
    add("目标", intent.get("goal"))
    add("范围", intent.get("scope_summary"))
    for section in intent.get("sections", []) or []:
        if isinstance(section, dict):
            add(HANDOFF_SECTION_LABELS.get(str(section.get("kind") or ""), "补充"), evidence(section.get("items")))
    for field_name, title in (
        ("confirmed_facts", "已确认"),
        ("demo_observations", "演示观察"),
        ("inferences", "推断"),
        ("ai_hypotheses", "待验证假设"),
    ):
        add(title, evidence(intent.get(field_name)))
    add("技术边界", intent.get("technical_boundary"))
    add("待确认", "\n".join(str(q) for q in (intent.get("open_questions") or []) if q))
    add("验收条件", "\n".join(str(c) for c in (intent.get("acceptance_criteria") or []) if c))
    add("下一步", intent.get("next_action"))

    materials: list[dict[str, Any]] = []
    for item in intent.get("media", []) or []:
        if not isinstance(item, dict):
            continue
        file_name = str(item.get("file_name") or "")
        mime = MEDIA_MIME_TYPES.get(Path(file_name).suffix.lower())
        if not mime:
            continue
        kind = "bundle" if mime == "application/zip" else mime.split("/")[0]
        materials.append(
            {
                "kind": kind,
                "media_id": str(item.get("media_id") or ""),
                "file_name": file_name,
                "title": file_name,
                "size_bytes": int(item.get("size_bytes") or 0),
                "mime": mime,
                "url": media_url_builder(item),
            }
        )
    for item in intent.get("external_links", []) or []:
        if not isinstance(item, dict):
            continue
        raw_url = str(item.get("url") or "")
        address = urlsplit(raw_url)
        if address.scheme in {"https", "http"} and address.hostname and address.username is None:
            materials.append(
                {
                    "kind": str(item.get("kind") or "link"),
                    "title": str(item.get("title") or address.hostname),
                    "url": raw_url,
                }
            )
    return {
        "format": "handoff",
        "title": str(intent.get("title") or ""),
        "intent_type": str(intent.get("intent_type") or "general_intent"),
        "collaboration_mode": str(intent.get("collaboration_mode") or "handoff"),
        "thread_id": str(intent.get("thread_id") or ""),
        "sections": sections,
        "materials": materials,
        "change_bundle": intent.get("change_bundle") if isinstance(intent.get("change_bundle"), dict) else None,
    }


def project_workspace_data(
    call: BrokerCall,
    record: dict[str, Any],
    viewer: str,
    query: str = "",
) -> tuple[dict[str, Any], dict[str, tuple[str, Any, Any]]]:
    pid = project_key(record)
    items: dict[str, dict[str, Any]] = {}
    references: dict[str, tuple[str, Any, Any]] = {}
    warnings: list[str] = []
    design_aliases: dict[str, set[tuple[str, str, str]]] = {}

    maintainer_ids = {
        str(entry["user_id"])
        for entry in (record.get("maintainers") or [])
        if isinstance(entry, dict) and entry.get("user_id")
    }
    is_project_maintainer = viewer in maintainer_ids
    roles: dict[str, str] = {
        str(entry["user_id"]): "项目维护者"
        for entry in (record.get("maintainers") or [])
        if isinstance(entry, dict) and entry.get("user_id")
    }
    for owner in record.get("member_user_ids") or []:
        roles.setdefault(str(owner), "项目成员")
    if record.get("created_by"):
        roles.setdefault(str(record["created_by"]), "项目创建者")
    if viewer:
        roles.setdefault(viewer, "当前访问者")

    def add(kind: str, title: str, owner: str, date: Any, text: Any, identifier: str, **extra: Any) -> None:
        clean_owner = str(owner or "未指定")
        roles.setdefault(clean_owner, "相关成员")
        items[identifier] = {
            "id": identifier,
            "kind": kind,
            "title": str(title or ""),
            "owner": clean_owner,
            "owner_user_id": clean_owner,
            "date": str(date or "")[:16].replace("T", " "),
            "text": str(text or ""),
            **extra,
        }

    def request(route: str, body: dict[str, Any], label: str) -> dict[str, Any]:
        try:
            result = call(route, body)
        except Exception as exc:
            warnings.append(f"{label}：{exc}")
            return {}
        if result.get("status") == "partial":
            warnings.append(f"{label}仅返回部分结果")
        elif result.get("reason") == "insufficient_owner_specific_evidence":
            return {}
        elif result.get("status") != "ok":
            warnings.append(f"{label}暂无可用结果")
            return {}
        return result

    workspaces = list(record.get("workspace_ids") or [])
    if not workspaces:
        warnings.append("项目尚未关联工作区")
    if len(workspaces) > 8:
        warnings.append("本次只查询前 8 个工作区")

    for workspace in workspaces[:8]:
        hint = workspace_hint(record, workspace)
        result = request(
            "/web/resources",
            {"scope": "project", "workspace": hint, "query": query, "limit": 100, "rerank": "off"},
            "项目资料",
        )
        if result.get("documents_truncated", result.get("truncated")):
            warnings.append("项目知识仅展示首批结果，可用搜索关键词缩小范围")
        if result.get("designs_truncated", result.get("truncated")):
            warnings.append("设计演进仅展示首批结果，可用搜索关键词缩小范围")
        for row in result.get("resources", []) or []:
            if not isinstance(row, dict):
                continue
            selector = row.get("exact_selector") or {}
            plane = selector.get("plane")
            if plane not in {"generic", "artifact", "generated"}:
                continue
            metadata = row.get("source", {}).get("metadata", {}) if isinstance(row.get("source"), dict) else {}
            is_design = plane == "generated" or metadata.get("route_scope") == "design_thinking"
            identifier = stable_key(pid, selector)
            resource_type = metadata.get("project_context_role") or row.get("resource_type")
            summary = (
                row.get("summary")
                or (row.get("content_index") or {}).get("summary")
                or row.get("description")
                or ""
            )
            fb = row.get("feedback") if isinstance(row.get("feedback"), dict) else {}
            owner_uid = str(row.get("owner_user_id") or "")
            add(
                "designs" if is_design else "docs",
                str(row.get("title") or ""),
                owner_uid,
                row.get("updated_at"),
                summary,
                identifier,
                resource_type=str(resource_type or ""),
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
                context=str(metadata.get("design_domain") or "项目资料"),
                source_format="text",
            )
            references[identifier] = (plane, selector, hint)
            if is_design:
                object_key = metadata.get("design_object_key")
                scope = selector.get("scope_ref")
                if object_key and scope and metadata.get("design_domain"):
                    items[identifier]["design_group"] = stable_key(
                        pid, scope, metadata["design_domain"], object_key
                    )
                    aliases = metadata.get("object_aliases") or []
                    if isinstance(aliases, list):
                        design_aliases[identifier] = {
                            (str(scope), str(metadata["design_domain"]), name.strip().casefold())
                            for name in aliases
                            if isinstance(name, str) and len(name.strip()) >= 4
                        }
                if plane == "artifact":
                    items[identifier]["filename"] = Path(
                        str((row.get("source") or {}).get("path_display") or "")
                    ).name
                documents: list[dict[str, Any]] = []
                generic_doc_names = {
                    "readme.md",
                    "spec.md",
                    "design.md",
                    "proposal.md",
                    "tasks.md",
                    "index.md",
                }
                for child in row.get("design_artifact_members", []) or []:
                    if not isinstance(child, dict):
                        continue
                    binding_display = str(child.get("binding_display") or "").replace("\\", "/").strip()
                    parts = [part for part in binding_display.split("/") if part]
                    if parts:
                        fname = parts[-1]
                        short_ref = (
                            f"{parts[-2]}/{fname}"
                            if len(parts) >= 2 and fname.casefold() in generic_doc_names
                            else fname
                        )
                    else:
                        short_ref = ""
                    raw_title = str(child.get("title") or "").strip()
                    if not raw_title and not short_ref:
                        continue
                    document: dict[str, Any] = {
                        "title": raw_title or short_ref,
                        "filename": short_ref,
                        "path": binding_display,
                        "document_role": str(child.get("document_role") or ""),
                    }
                    if child.get("summary"):
                        document["text"] = str(child.get("summary") or "")
                    child_selector = child.get("exact_selector") or {}
                    if plane == "artifact" and child_selector.get("plane") == "artifact":
                        document["text"] = str(child.get("summary") or "")
                        if "full_text" in (child.get("allowed_read_operations") or []):
                            child_id = stable_key(pid, identifier, child_selector)
                            document["id"] = child_id
                            references[child_id] = ("artifact", child_selector, hint)
                    elif plane == "generated" and all(
                        child.get(field)
                        for field in (
                            "canonical_resource_id",
                            "canonical_view_id",
                            "full_version_digest",
                            "governed_scope_ref",
                        )
                    ):
                        child_id = stable_key(
                            pid, identifier, child["canonical_view_id"], child["full_version_digest"]
                        )
                        document["id"] = child_id
                        references[child_id] = ("design_member", selector, child)
                    elif plane != "generated":
                        continue
                    if document not in documents:
                        documents.append(document)
                items[identifier].update(
                    documents=documents,
                    snapshot=(plane == "generated"),
                    documents_truncated=bool(row.get("design_artifact_members_truncated")),
                )

    plans = {
        identifier: aliases
        for identifier, aliases in design_aliases.items()
        if not items[identifier].get("snapshot") and not (items[identifier].get("feedback") or {}).get("archived")
    }
    plan_groups = {items[identifier].get("design_group") for identifier in plans}
    for identifier, aliases in design_aliases.items():
        item = items[identifier]
        if not item.get("snapshot") or item.get("documents") or item.get("design_group") in plan_groups:
            continue
        matches = [plan for plan, names in plans.items() if aliases & names]
        if len(matches) == 1:
            item["related_plan_id"] = matches[0]

    # v4: Public project work route retired; load MD-First Playbooks in a single call!
    pb_res = request(
        "/playbooks/list",
        {"project_id": record["project_id"], "include_body": True, "include_archived": False},
        "团队实战流程",
    )
    for pb in pb_res.get("playbooks", []) or []:
        if not isinstance(pb, dict):
            continue
        pb_id = str(pb.get("id") or "")
        if not pb_id:
            continue
        owner = str(pb.get("owner_user_id") or "")
        if owner and owner not in roles:
            roles[owner] = str(pb.get("owner_role") or "成员")
        pb_status = str(pb.get("status") or "draft")
        pb_kind = str(pb.get("kind") or "workflow")
        pb_item_id = stable_key(pid, pb_id)
        add(
            "methods",
            str(pb.get("title") or ""),
            owner,
            pb.get("updated_at"),
            str(pb.get("summary") or ""),
            pb_item_id,
            resource_id=pb_id,
            playbook_id=pb_id,
            canonical_resource_id=pb_id,
            playbook_kind=pb_kind,
            playbook_status=pb_status,
            visibility=str(pb.get("visibility") or "project"),
            owner_name=str(pb.get("owner_name") or ""),
            owner_role=str(pb.get("owner_role") or ""),
            body=str(pb.get("body") or ""),
            triggers=list(pb.get("triggers") or []),
            tools_used=list(pb.get("tools_used") or []),
            skills_used=list(pb.get("skills_used") or []),
            touched_patterns=list(pb.get("touched_patterns") or []),
            error_signatures=list(pb.get("error_signatures") or []),
            stale_anchors=list(pb.get("stale_anchors") or []),
            revision=int(pb.get("revision", 1) or 1),
            rel_path=str(pb.get("rel_path") or ""),
            feedback=pb.get("feedback") if isinstance(pb.get("feedback"), dict) else None,
            needs_review=bool(pb.get("needs_review", False)),
            is_owner=(owner == viewer),
            confirmation_state=("owner_confirmed" if pb_status == "confirmed" else "inferred"),
            context=pb_kind,
            resource_type=pb_kind,
            inferred=(pb_status != "confirmed"),
            advice="",
        )
        references[pb_item_id] = (
            "playbook",
            {"playbook_id": pb_id, "owner_user_id": owner, "revision": int(pb.get("revision", 1) or 1)},
            None,
        )

    members = [
        {
            "id": stable_key(owner),
            "user": owner,
            "title": owner,
            "role": role,
            "kind": "members",
            "avatar": index % 8,
        }
        for index, (owner, role) in enumerate(roles.items())
    ]
    for row in items.values():
        row["owner"] = stable_key(row["owner"])

    return (
        {
            "id": pid,
            "project_id": str(record.get("project_id") or ""),
            "name": str(record.get("display_name") or ""),
            "governance": str(record.get("governance_state") or "private"),
            "workspace_ids": workspaces,
            "warnings": list(dict.fromkeys(warnings)),
            "members": members,
            "items": sorted(items.values(), key=lambda row: str(row.get("date") or ""), reverse=True),
        },
        references,
    )


def _read_sliced_pages(
    call: BrokerCall,
    request_body: dict[str, Any],
    digest: str,
    child: dict[str, Any] | None = None,
) -> str:
    chunks: list[str] = []
    selected: Any = None
    body = dict(request_body)
    for _ in range(16):
        if child is not None:
            envelope = call("/generated/design-member/resolve", dict(body))
            result = envelope.get("result", {}) if isinstance(envelope, dict) else {}
            if result.get("status") == "readable_now":
                actual = envelope.get("artifact_exact_selector", {})
                if (
                    envelope.get("status") != "ok"
                    or envelope.get("operation") != "full_text"
                    or envelope.get("parent_exact_selector") != body["parent_exact_selector"]
                    or actual.get("plane") != "artifact"
                    or actual.get("content_digest") != digest
                    or actual.get("canonical_resource_id") != child["canonical_resource_id"]
                    or actual.get("canonical_view_id") != child["canonical_view_id"]
                    or actual.get("scope_ref") != child["governed_scope_ref"]
                    or result.get("resource_id") != child["canonical_view_id"]
                    or result.get("start_line") != body["start_line"]
                    or (selected is not None and selected != actual)
                ):
                    raise ProjectionUnavailable("历史引用的版本不匹配，请刷新后重新选择")
                selected = actual
            elif result.get("reason") == "design_member_owner_read_response_invalid":
                raise ProjectionUnavailable("来源端返回的文档格式无法验证，请检查服务版本")
        else:
            result = call("/read-through-slice", {**body, "nonce": secrets.token_hex(16)})
        if result.get("status") != "readable_now" or result.get("loaded_mode") != "full_text":
            raise ProjectionUnavailable(
                {
                    "stale": "资料版本已变化，请刷新列表",
                    "owner_offline": "来源设备离线，暂时只能查看摘要",
                    "missing": "来源设备上找不到这个版本的文档",
                    "needs_permission": "当前账号没有原文权限",
                    "forbidden": "当前账号没有原文权限",
                }.get(str(result.get("status") or ""), "暂时只能查看摘要，原文不可用")
            )
        if result.get("content_hash") != digest:
            raise ProjectionUnavailable("原文版本与列表不一致，请刷新列表")
        chunks.append(str(result.get("content") or ""))
        if result.get("at_source_end") is True:
            return "\n".join(chunks)
        next_start = int(result.get("next_start_line") or 0)
        if next_start <= int(body["start_line"]):
            break
        body["start_line"] = next_start
    raise ProjectionUnavailable("原文不完整或超过阅读上限，请在 Agent 中查看")


def fetch_source_content(call: BrokerCall, reference: tuple[str, Any, Any]) -> str:
    kind, selector, extra = reference
    if kind == "playbook":
        res = call("/playbooks/read", {"playbook_id": selector["playbook_id"]})
        if res.get("status") != "ok" or not isinstance(res.get("playbook"), dict):
            raise ProjectionUnavailable("该实战流程已删除或无权读取")
        return str(res["playbook"].get("body") or "")
    if kind == "generated":
        result = call(
            "/generated/read",
            {
                "canonical_resource_id": selector["canonical_resource_id"],
                "exact_revision": selector["canonical_revision"],
                "operation": "full_text",
                "scope_ref": selector["scope_ref"],
                "grant_id": selector["grant_id"],
            },
        )
        if result.get("status") not in {"ok", "readable_now"}:
            raise ProjectionUnavailable("设计版本已变更或授权失效")
        return str(result.get("content") or "")
    if kind == "work":
        result = call(
            "/public-project-work/context",
            {
                "project_id": selector["project_id"],
                "selector": selector,
                "operation": "full_text",
            },
        )
        if result.get("exact_selector") != selector or not isinstance(result.get("content"), str):
            raise ProjectionUnavailable("暂无可读工作记录或记录已更新")
        return result["content"]
    if kind == "design_member":
        request_body = {
            "parent_exact_selector": selector,
            "member_canonical_view_id": extra["canonical_view_id"],
            "operation": "full_text",
            "line_count": 400,
            "start_line": 1,
        }
        return _read_sliced_pages(call, request_body, extra["full_version_digest"], extra)
    request_body = {
        "resource_id": selector["resource_id"],
        "requester": {},
        "workspace": extra,
        "exact_selector": selector,
        "operation": "full_text",
        "line_count": 400,
        "start_line": 1,
    }
    if kind == "artifact":
        request_body.update(
            expected_canonical_record_revision=selector["canonical_record_revision"],
            expected_canonical_view_revision=selector["canonical_view_revision"],
            expected_full_content_digest=selector["content_digest"],
        )
    return _read_sliced_pages(call, request_body, selector["content_digest"])


def parse_design_outline(content: str) -> list[dict[str, Any]]:
    parts = re.split(r"(?m)^##\s+演进过程[ \t]*\r?$", content or "", maxsplit=1)
    if len(parts) != 2:
        return []
    history = parts[1].strip()
    groups: dict[str, list[dict[str, Any]]] = {}
    topic = ""
    for raw in history.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.match(r"^##\s+", line):
            # Stop at the next level-2 section so trailing notes never invalidate the outline.
            break
        if line.startswith("### "):
            topic = line[4:].strip()
            continue
        if not topic or not line.startswith("- "):
            continue
        fields = [field.strip() for field in re.split(r"[|｜]", line[2:], maxsplit=2)]
        if len(fields) != 3 or not all(fields):
            continue
        entry = {"title": fields[0], "change": fields[1], "reason": fields[2], "paragraphs": []}
        rows = groups.setdefault(topic, [])
        if entry not in rows:
            rows.append(entry)
    return [{"title": name, "changes": changes} for name, changes in groups.items() if changes]


def build_module_brief(data: dict[str, Any], topic: str = "") -> dict[str, Any]:
    query = str(topic or "").strip().lower()
    tokens = [tok for tok in re.split(r"[\s,，、/|]+", query) if tok]
    items = data.get("items") or []

    def _searchable_text(item: dict[str, Any]) -> tuple[str, str]:
        title = str(item.get("title") or "").lower()
        parts: list[str] = [
            title,
            str(item.get("text") or ""),
            str(item.get("context") or ""),
            str(item.get("resource_type") or ""),
            str(item.get("owner_name") or ""),
            str(item.get("owner_user_id") or ""),
            str(item.get("advice") or ""),
            str(item.get("body") or "")[:2000],
        ]
        for list_field in (
            "triggers",
            "tools_used",
            "skills_used",
            "touched_patterns",
            "error_signatures",
        ):
            vals = item.get(list_field)
            if isinstance(vals, list) and vals:
                parts.extend(str(v) for v in vals if v)
        return title, " ".join(parts).lower()

    def _match_score(item: dict[str, Any]) -> int:
        if not tokens:
            return 1
        title, hay = _searchable_text(item)
        hits = sum(1 for tok in tokens if tok in hay)
        if hits == 0:
            return 0
        score = hits * 10
        if query and query in hay:
            score += 5
        score += sum(2 for tok in tokens if tok in title)
        return score

    def select_top(kind: str, *, filter_archived: bool) -> list[dict[str, Any]]:
        scored: list[tuple[int, int, dict[str, Any]]] = []
        for idx, item in enumerate(items):
            if item.get("kind") != kind:
                continue
            if filter_archived and (item.get("feedback") or {}).get("archived"):
                continue
            score = _match_score(item)
            if score > 0:
                scored.append((score, -idx, item))
        if tokens:
            scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return [row[2] for row in scored[:6]]

    rules = select_top("docs", filter_archived=True)
    designs = select_top("designs", filter_archived=True)
    methods = select_top("methods", filter_archived=False)

    heading = f"# 模块接手简报：{data['name']}" + (f" · {topic.strip()}" if query else "")
    lines = [heading, "", "## 1. 核心规则与项目知识"]
    if rules:
        lines.extend(f"- **{r['title']}** — {r.get('text') or '（暂无摘要）'}" for r in rules)
    else:
        lines.append("- （暂无匹配规则/知识）")
    lines.extend(["", "## 2. 设计演进与决策"])
    if designs:
        lines.extend(f"- **{d['title']}** — {d.get('text') or '（暂无摘要）'}" for d in designs)
    else:
        lines.append("- （暂无匹配设计演进）")
    lines.extend(["", "## 3. 团队实战操作流与避坑经验 (Playbooks)"])
    if methods:
        for m in methods:
            author = m.get("owner_name") or m.get("owner_user_id") or ""
            lines.append(f"- **{m['title']}**（{author}） — {m.get('text') or ''}")
            if m.get("skills_used"):
                lines.append(f"  - 优先读取 Skill/规则：{', '.join(m['skills_used'][:6])}")
            if m.get("tools_used"):
                lines.append(f"  - 涉及工具链：{', '.join(m['tools_used'][:6])}")
    else:
        lines.append("- （暂无匹配实战流程）")

    return {
        "status": "ok",
        "project_name": data["name"],
        "topic": topic.strip(),
        "counts": {
            "rules": len(rules),
            "designs": len(designs),
            "methods": len(methods),
        },
        "rules": [{"id": r["id"], "title": r["title"], "summary": r.get("text", "")} for r in rules],
        "designs": [{"id": d["id"], "title": d["title"], "summary": d.get("text", "")} for d in designs],
        "methods": [
            {
                "id": m["id"],
                "playbook_id": m.get("playbook_id", ""),
                "title": m["title"],
                "owner": m.get("owner_name") or m.get("owner_user_id", ""),
                "summary": m.get("text", ""),
                "tools_used": m.get("tools_used", []),
                "skills_used": m.get("skills_used", []),
            }
            for m in methods
        ],
        "brief_markdown": "\n".join(lines),
    }


_SHEET_HEADER_RE = re.compile(r"^##\s+Sheet\s+`([^`]+)`\s*(?:\(([^)]*)\))?\s*$")
_ROW_LINE_RE = re.compile(r"^-\s+`\[([+~-])([^\]]+)\]`\s*(.*)$")
_MODIFIED_CELL_RE = re.compile(r"^(.+?):\s*`([^`]*)`\s*→\s*`([^`]*)`$")
_KV_CELL_RE = re.compile(r"^([^=`]+)=`([^`]*)`$")


def parse_excel_diff_markdown(markdown: str) -> list[dict[str, Any]]:
    """Parse ``diff_xlsx_bytes`` Markdown into structured sheet & row diffs for UI tables."""

    sheets: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for raw in (markdown or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        sheet_match = _SHEET_HEADER_RE.match(line)
        if sheet_match:
            current = {
                "name": sheet_match.group(1),
                "summary": str(sheet_match.group(2) or "").strip(),
                "notes": [],
                "rows": [],
            }
            sheets.append(current)
            continue
        if current is None:
            continue
        row_match = _ROW_LINE_RE.match(line)
        if row_match:
            sign, label, body = row_match.group(1), row_match.group(2).strip(), row_match.group(3).strip()
            kind = {"+": "added", "~": "modified", "-": "deleted"}.get(sign, "modified")
            cells: list[dict[str, str]] = []
            for segment in [part.strip() for part in body.split(" | ") if part.strip()]:
                mod_m = _MODIFIED_CELL_RE.match(segment)
                if mod_m:
                    cells.append(
                        {
                            "column": mod_m.group(1).strip(),
                            "old_value": mod_m.group(2),
                            "new_value": mod_m.group(3),
                        }
                    )
                    continue
                kv_m = _KV_CELL_RE.match(segment)
                if kv_m:
                    col = kv_m.group(1).strip()
                    val = kv_m.group(2)
                    cells.append(
                        {
                            "column": col,
                            "old_value": val if kind == "deleted" else "",
                            "new_value": "" if kind == "deleted" else val,
                        }
                    )
                    continue
                cells.append({"column": "", "old_value": "", "new_value": segment})
            current["rows"].append(
                {
                    "kind": kind,
                    "label": label,
                    "cells": cells,
                    "raw": body,
                }
            )
            continue
        if line.startswith("- "):
            current["notes"].append(line[2:].strip())
    return sheets
