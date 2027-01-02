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
    *,
    status_filter: str = "",
    query: str = "",
    offset: int = 0,
    limit: int = 50,
    summary_only: bool = False,
    direction: str = "received",
    has_replies: bool = False,
    archived: str = "active",
) -> dict[str, Any]:
    clean_direction = str(direction or "received").strip().lower()
    if clean_direction not in {"received", "sent", "all"}:
        clean_direction = "received"
    clean_archived = str(archived or "active").strip().lower()
    if clean_archived not in {"active", "archived", "all"}:
        clean_archived = "active"
    req_body: dict[str, Any] = {}
    if clean_direction != "received":
        req_body["direction"] = clean_direction
    if has_replies:
        req_body["has_replies"] = True
    if clean_archived != "active":
        req_body["archived"] = clean_archived
    if status_filter:
        req_body["status_filter"] = status_filter
    if query:
        req_body["query"] = query
    if offset:
        req_body["offset"] = max(0, int(offset))
    if summary_only:
        req_body["summary_only"] = True
        req_body["limit"] = max(0, min(int(limit), 50))
    elif limit != 50:
        req_body["limit"] = max(1, min(int(limit), 50))
    data = call("/web/inbox", req_body)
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
        item_direction = str(item.get("direction") or "received")
        raw_recipients = item.get("recipients")
        recipients_list = [r for r in raw_recipients if isinstance(r, dict)] if isinstance(raw_recipients, list) else []
        rec_summary = item.get("recipient_summary") if isinstance(item.get("recipient_summary"), dict) else {
            "total": len(recipients_list),
            "pending": sum(1 for r in recipients_list if r.get("status") == "pending"),
            "acknowledged": sum(1 for r in recipients_list if r.get("status") == "acknowledged"),
            "resolved": sum(1 for r in recipients_list if r.get("status") == "resolved"),
        }
        direct_replies = int(item.get("reply_count") or 0)
        thread_replies = int(item.get("thread_reply_count", direct_replies) or 0)
        latest_reply = item.get("latest_reply") if isinstance(item.get("latest_reply"), dict) else None
        last_activity_at = str(item.get("last_activity_at") or item.get("created_at") or "")
        projected = {
            "id": str(item.get("handoff_id") or ""),
            "handoff_id": str(item.get("handoff_id") or ""),
            "revision": int(item.get("intent_revision") or 1),
            "kind": "feedback",
            "owner": stable_key(str(item.get("sender_user_id") or "")),
            "sender": str(item.get("sender_user_id") or ""),
            "sender_display_name": str(item.get("sender_display_name") or ""),
            "direction": item_direction,
            "is_sender": bool(item.get("is_sender", item_direction in {"sent", "both"})),
            "is_recipient": bool(item.get("is_recipient", item_direction in {"received", "both"})),
            "recipients": recipients_list,
            "recipient_summary": rec_summary,
            "date": str(item.get("created_at") or "")[:16].replace("T", " "),
            "created_at": str(item.get("created_at") or ""),
            "last_activity_at": last_activity_at,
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
            "context": "我发出" if item_direction == "sent" else ("自发自收" if item_direction == "both" else "同步给我"),
            "recipient_status": str(item.get("recipient_status") or "pending"),
            "recipient_note": str(item.get("recipient_note") or ""),
            "recipient_updated_at": str(item.get("recipient_updated_at") or ""),
            "reply_count": direct_replies,
            "thread_reply_count": thread_replies,
            "thread_handoff_count": int(item.get("thread_handoff_count", 1) or 1),
            "latest_reply": latest_reply,
            "archived": bool(item.get("archived", False)),
            "archived_at": str(item.get("archived_at") or ""),
            "has_change_bundle": bool(item.get("change_bundle") or item.get("has_change_bundle")),
            **({"change_bundle": item["change_bundle"]} if isinstance(item.get("change_bundle"), dict) else {}),
        }
        flat_items.append(projected)
        if matched_pid:
            by_project[matched_pid].append(projected)
    total = int(data.get("total", len(flat_items)) or 0)
    total_all = int(data.get("total_all", total) or 0)
    pending_count = int(
        data.get(
            "pending_count",
            sum(1 for item in flat_items if item["recipient_status"] == "pending"),
        )
        or 0
    )
    acknowledged_count = int(
        data.get(
            "acknowledged_count",
            sum(1 for item in flat_items if item["recipient_status"] == "acknowledged"),
        )
        or 0
    )
    resolved_count = int(
        data.get(
            "resolved_count",
            sum(1 for item in flat_items if item["recipient_status"] == "resolved"),
        )
        or 0
    )
    replied_count = int(
        data.get(
            "replied_count",
            sum(1 for item in flat_items if item["thread_reply_count"] > 0),
        )
        or 0
    )
    archived_count = int(data.get("archived_count", 0) or 0)
    received_pending_count = int(data.get("received_pending_count", pending_count) or 0)
    raw_dir_counts = data.get("direction_counts") if isinstance(data.get("direction_counts"), dict) else None
    direction_counts = (
        {
            "all": int(raw_dir_counts.get("all", total_all) or 0),
            "received": int(raw_dir_counts.get("received", total_all) or 0),
            "sent": int(raw_dir_counts.get("sent", 0) or 0),
        }
        if raw_dir_counts is not None
        else {"all": total_all, "received": total_all, "sent": 0}
    )
    return {
        "direction": str(data.get("direction") or clean_direction),
        "items": flat_items,
        "by_project": by_project,
        "total": total,
        "total_all": total_all,
        "pending_count": pending_count,
        "acknowledged_count": acknowledged_count,
        "resolved_count": resolved_count,
        "replied_count": replied_count,
        "archived_count": archived_count,
        "received_pending_count": received_pending_count,
        "direction_counts": direction_counts,
        "offset": int(data.get("offset", offset) or 0),
        "limit": int(data.get("limit", limit) or 0),
        "has_more": bool(data.get("has_more", False)),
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


_GENERIC_DOC_NAMES = {
    "readme.md",
    "spec.md",
    "design.md",
    "proposal.md",
    "tasks.md",
    "index.md",
}


def _build_project_roles(record: dict[str, Any], viewer: str) -> tuple[dict[str, str], bool]:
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
    return roles, is_project_maintainer


def _call_project_web_resources(
    call: BrokerCall,
    record: dict[str, Any],
    payload: dict[str, Any],
    warnings: list[str],
    label: str = "项目资料",
) -> tuple[dict[str, Any], dict[str, str]]:
    """Query `/web/resources` once for the project's canonical scope.

    Under `scope="project"`, central broker resolves any workspace in the project
    to the exact same project-level `GovernedScope` across Generic, Artifact, and
    Designs Vault planes. Falling back across workspaces only on failure avoids
    repeating identical full-project scans up to 8 times serially.
    """
    workspaces = list(record.get("workspace_ids") or [])
    if not workspaces:
        warnings.append("项目尚未关联工作区")
        return {}, workspace_hint(record, "")

    last_error = ""
    for workspace in workspaces[:8]:
        hint = workspace_hint(record, workspace)
        try:
            result = call("/web/resources", {**payload, "scope": "project", "workspace": hint})
        except Exception as exc:
            last_error = str(exc)
            continue
        status = str(result.get("status") or "")
        if status in {"ok", "partial"}:
            if status == "partial":
                warnings.append(f"{label}仅返回部分结果")
            return result, hint
        if result.get("reason") == "insufficient_owner_specific_evidence":
            return {}, hint
        last_error = str(result.get("reason") or status or "unavailable")
    if last_error:
        warnings.append(f"{label}：{last_error}")
    else:
        warnings.append(f"{label}暂无可用结果")
    return {}, workspace_hint(record, workspaces[0])


def _project_resource_rows(
    pid: str,
    hint: dict[str, str],
    viewer: str,
    is_project_maintainer: bool,
    resources: list[dict[str, Any]],
    roles: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, Any, Any]], dict[str, set[tuple[str, str, str]]]]:
    projected_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    references: dict[str, tuple[str, Any, Any]] = {}
    design_aliases: dict[str, set[tuple[str, str, str]]] = {}

    for row in resources or []:
        if not isinstance(row, dict):
            continue
        selector = row.get("exact_selector") or {}
        plane = selector.get("plane")
        if plane not in {"generic", "artifact", "generated"}:
            continue
        metadata = row.get("source", {}).get("metadata", {}) if isinstance(row.get("source"), dict) else {}
        is_design = plane == "generated" or metadata.get("route_scope") == "design_thinking"
        identifier = stable_key(pid, selector)
        if identifier in seen_ids:
            continue
        seen_ids.add(identifier)
        resource_type = metadata.get("project_context_role") or row.get("resource_type")
        summary = (
            row.get("summary")
            or (row.get("content_index") or {}).get("summary")
            or row.get("description")
            or ""
        )
        fb = row.get("feedback") if isinstance(row.get("feedback"), dict) else {}
        owner_uid = str(row.get("owner_user_id") or "")
        clean_owner = owner_uid or "未指定"
        roles.setdefault(clean_owner, "相关成员")

        item: dict[str, Any] = {
            "id": identifier,
            "kind": "designs" if is_design else "docs",
            "title": str(row.get("title") or ""),
            "owner": stable_key(clean_owner),
            "owner_user_id": clean_owner,
            "date": str(row.get("updated_at") or "")[:16].replace("T", " "),
            "text": str(summary or ""),
            "resource_type": str(resource_type or ""),
            "resource_id": str(row.get("resource_id") or ""),
            "feedback": {
                "helpful": int(fb.get("helpful") or 0),
                "outdated": int(fb.get("outdated") or 0),
                "inaccurate": int(fb.get("inaccurate") or 0),
                "archived": bool(fb.get("archived")),
                "pinned": bool(fb.get("pinned")),
                "viewer_vote": str(fb.get("viewer_vote") or ""),
            },
            "can_curate": bool(is_project_maintainer or (owner_uid and owner_uid == viewer)),
            "context": str(metadata.get("design_domain") or "项目资料"),
            "source_format": "text",
        }
        references[identifier] = (plane, selector, hint)
        if is_design:
            object_key = metadata.get("design_object_key")
            scope = selector.get("scope_ref")
            if object_key and scope and metadata.get("design_domain"):
                item["design_group"] = stable_key(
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
                item["filename"] = Path(
                    str((row.get("source") or {}).get("path_display") or "")
                ).name
            documents: list[dict[str, Any]] = []
            raw_children = [
                child
                for child in (row.get("design_artifact_members", []) or [])
                if isinstance(child, dict)
            ]
            deduped_children: list[dict[str, Any]] = []
            child_vid_index: dict[str, int] = {}
            for child in raw_children:
                c_vid = str(
                    child.get("canonical_view_id")
                    or (child.get("exact_selector") or {}).get("canonical_view_id")
                    or ""
                ).strip()
                if c_vid and c_vid in child_vid_index:
                    deduped_children[child_vid_index[c_vid]] = child
                else:
                    if c_vid:
                        child_vid_index[c_vid] = len(deduped_children)
                    deduped_children.append(child)
            for child in deduped_children:
                binding_display = str(child.get("binding_display") or "").replace("\\", "/").strip()
                parts = [part for part in binding_display.split("/") if part]
                if parts:
                    fname = parts[-1]
                    short_ref = (
                        f"{parts[-2]}/{fname}"
                        if len(parts) >= 2 and fname.casefold() in _GENERIC_DOC_NAMES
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
            item.update(
                documents=documents,
                snapshot=(plane == "generated"),
                documents_truncated=bool(row.get("design_artifact_members_truncated")),
            )
        projected_items.append(item)
    return projected_items, references, design_aliases


def _project_playbook_rows(
    pid: str,
    viewer: str,
    playbooks: list[dict[str, Any]],
    roles: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, Any, Any]]]:
    projected_items: list[dict[str, Any]] = []
    references: dict[str, tuple[str, Any, Any]] = {}
    for pb in playbooks or []:
        if not isinstance(pb, dict):
            continue
        pb_id = str(pb.get("id") or "")
        if not pb_id:
            continue
        owner = str(pb.get("owner_user_id") or "")
        clean_owner = owner or "未指定"
        if owner and owner not in roles:
            roles[owner] = str(pb.get("owner_role") or "成员")
        else:
            roles.setdefault(clean_owner, "相关成员")
        pb_status = str(pb.get("status") or "draft")
        pb_kind = str(pb.get("kind") or "workflow")
        pb_item_id = stable_key(pid, pb_id)
        item: dict[str, Any] = {
            "id": pb_item_id,
            "kind": "methods",
            "title": str(pb.get("title") or ""),
            "owner": stable_key(clean_owner),
            "owner_user_id": clean_owner,
            "date": str(pb.get("updated_at") or "")[:16].replace("T", " "),
            "text": str(pb.get("summary") or ""),
            "resource_id": pb_id,
            "playbook_id": pb_id,
            "canonical_resource_id": pb_id,
            "playbook_kind": pb_kind,
            "playbook_status": pb_status,
            "visibility": str(pb.get("visibility") or "project"),
            "owner_name": str(pb.get("owner_name") or ""),
            "owner_role": str(pb.get("owner_role") or ""),
            "triggers": list(pb.get("triggers") or []),
            "tools_used": list(pb.get("tools_used") or []),
            "skills_used": list(pb.get("skills_used") or []),
            "touched_patterns": list(pb.get("touched_patterns") or []),
            "error_signatures": list(pb.get("error_signatures") or []),
            "stale_anchors": list(pb.get("stale_anchors") or []),
            "revision": int(pb.get("revision", 1) or 1),
            "rel_path": str(pb.get("rel_path") or ""),
            "feedback": pb.get("feedback") if isinstance(pb.get("feedback"), dict) else None,
            "needs_review": bool(pb.get("needs_review", False)),
            "is_owner": (owner == viewer),
            "confirmation_state": ("owner_confirmed" if pb_status == "confirmed" else "inferred"),
            "context": pb_kind,
            "resource_type": pb_kind,
            "inferred": (pb_status != "confirmed"),
            "advice": "",
        }
        if "body" in pb and pb.get("body") is not None:
            item["body"] = str(pb.get("body") or "")
        projected_items.append(item)
        references[pb_item_id] = (
            "playbook",
            {"playbook_id": pb_id, "owner_user_id": owner, "revision": int(pb.get("revision", 1) or 1)},
            None,
        )
    return projected_items, references


def _format_members(roles: dict[str, str], counts: dict[str, int] | None = None) -> list[dict[str, Any]]:
    count_map = counts or {}
    return [
        {
            "id": stable_key(owner),
            "user": owner,
            "title": owner,
            "role": role,
            "kind": "members",
            "avatar": index % 8,
            **({"item_count": int(count_map.get(owner, 0) or 0)} if counts is not None else {}),
        }
        for index, (owner, role) in enumerate(roles.items())
    ]


def project_overview_data(
    record: dict[str, Any],
    viewer: str,
    *,
    resources_summary: dict[str, Any],
    resources_hint: dict[str, str],
    playbooks_summary: dict[str, Any],
    inbox_summary: dict[str, Any],
    conflict_summary: dict[str, Any],
    warnings: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, tuple[str, Any, Any]]]:
    """Build a compact Project Overview snapshot from lightweight summary responses."""
    pid = project_key(record)
    roles, is_project_maintainer = _build_project_roles(record, viewer)
    warn_list = list(warnings or [])
    references: dict[str, tuple[str, Any, Any]] = {}

    res_items, res_refs, _ = _project_resource_rows(
        pid,
        resources_hint,
        viewer,
        is_project_maintainer,
        list(resources_summary.get("resources") or []),
        roles,
    )
    references.update(res_refs)

    pb_items, pb_refs = _project_playbook_rows(
        pid,
        viewer,
        list(playbooks_summary.get("playbooks") or []),
        roles,
    )
    references.update(pb_refs)

    owner_counts: dict[str, int] = {}
    for uid, cnt in (resources_summary.get("owner_counts") or {}).items():
        clean_uid = str(uid or "").strip()
        if clean_uid:
            roles.setdefault(clean_uid, "相关成员")
            owner_counts[clean_uid] = owner_counts.get(clean_uid, 0) + int(cnt or 0)
    for item in pb_items:
        uid = str(item.get("owner_user_id") or "").strip()
        if uid:
            owner_counts.setdefault(uid, owner_counts.get(uid, 0))

    recent_items = sorted(
        [*res_items, *pb_items],
        key=lambda row: str(row.get("date") or ""),
        reverse=True,
    )[:8]

    members = _format_members(roles, counts=owner_counts)
    doc_count = int(resources_summary.get("doc_count", 0) or 0)
    design_count = int(resources_summary.get("design_count", 0) or 0)
    method_count = int(playbooks_summary.get("total_all", playbooks_summary.get("total", len(pb_items))) or 0)
    confirmed_methods = int(playbooks_summary.get("confirmed_count", 0) or 0)
    inbox_pending = int(
        inbox_summary.get("received_pending_count", inbox_summary.get("pending_count", 0)) or 0
    )
    dir_counts = inbox_summary.get("direction_counts") if isinstance(inbox_summary.get("direction_counts"), dict) else {}
    inbox_total = int(
        dir_counts.get("all", inbox_summary.get("total_all", inbox_summary.get("total", 0))) or 0
    )
    inbox_received_total = int(dir_counts.get("received", inbox_total) or 0)
    inbox_sent_total = int(dir_counts.get("sent", 0) or 0)
    conflict_overlaps = int(((conflict_summary.get("summary") or {}).get("overlap_files")) or 0)

    return (
        {
            "id": pid,
            "project_id": str(record.get("project_id") or ""),
            "name": str(record.get("display_name") or ""),
            "governance": str(record.get("governance_state") or "private"),
            "workspace_ids": list(record.get("workspace_ids") or []),
            "warnings": list(dict.fromkeys(warn_list)),
            "members": members,
            "counts": {
                "docs": doc_count,
                "designs": design_count,
                "methods": method_count,
                "confirmed_methods": confirmed_methods,
                "members": len(members),
                "inbox_pending": inbox_pending,
                "inbox_total": inbox_total,
                "inbox_received_total": inbox_received_total,
                "inbox_sent_total": inbox_sent_total,
                "conflict_overlaps": conflict_overlaps,
            },
            "recent_items": recent_items,
            "recent_inbox": list(inbox_summary.get("items") or [])[:6],
        },
        references,
    )


def project_member_items_page(
    call: BrokerCall,
    record: dict[str, Any],
    viewer: str,
    *,
    member_user_id: str = "",
    kind: str = "all",
    query: str = "",
    offset: int = 0,
    limit: int = 20,
) -> tuple[dict[str, Any], dict[str, tuple[str, Any, Any]]]:
    """Fetch member list and paginated contributions for a selected project member."""
    pid = project_key(record)
    roles, _ = _build_project_roles(record, viewer)
    members = _format_members(roles)
    target_user = str(member_user_id or "").strip()
    if not target_user and members:
        target_user = str(members[0]["user"])
    safe_offset = max(0, int(offset or 0))
    safe_limit = max(1, min(int(limit or 20), 60))
    clean_kind = str(kind or "all").strip().casefold()
    if clean_kind not in {"all", "docs", "designs", "methods"}:
        clean_kind = "all"

    if not target_user:
        return (
            {
                "project_id": pid,
                "members": members,
                "selected_user": "",
                "items": [],
                "total": 0,
                "kind_counts": {},
                "offset": safe_offset,
                "limit": safe_limit,
                "has_more": False,
            },
            {},
        )

    refs: dict[str, tuple[str, Any, Any]] = {}
    kind_counts: dict[str, int] = {}

    if clean_kind == "docs":
        page, r = project_docs_page(
            call, record, viewer, query=query, owner_user_id=target_user, offset=safe_offset, limit=safe_limit
        )
        refs.update(r)
        kind_counts["docs"] = int(page.get("total_all", page.get("total", 0)) or 0)
        return (
            {
                "project_id": pid,
                "members": members,
                "selected_user": target_user,
                "items": page["items"],
                "total": page["total"],
                "kind_counts": kind_counts,
                "offset": safe_offset,
                "limit": safe_limit,
                "has_more": page["has_more"],
            },
            refs,
        )

    if clean_kind == "designs":
        page, r = project_designs_page(
            call, record, viewer, query=query, owner_user_id=target_user, offset=safe_offset, limit=safe_limit
        )
        refs.update(r)
        kind_counts["designs"] = int(page.get("total_all", page.get("total", 0)) or 0)
        return (
            {
                "project_id": pid,
                "members": members,
                "selected_user": target_user,
                "items": page["items"],
                "total": page["total"],
                "kind_counts": kind_counts,
                "offset": safe_offset,
                "limit": safe_limit,
                "has_more": page["has_more"],
            },
            refs,
        )

    if clean_kind == "methods":
        page, r = project_methods_page(
            call, record, viewer, query=query, owner_user_id=target_user, offset=safe_offset, limit=safe_limit
        )
        refs.update(r)
        kind_counts["methods"] = int(page.get("total_all", page.get("total", 0)) or 0)
        return (
            {
                "project_id": pid,
                "members": members,
                "selected_user": target_user,
                "items": page["items"],
                "total": page["total"],
                "kind_counts": kind_counts,
                "offset": safe_offset,
                "limit": safe_limit,
                "has_more": page["has_more"],
            },
            refs,
        )

    # Combined view for selected member: fetch bounded pages per plane and merge by date
    per_plane_limit = min(60, safe_offset + safe_limit)
    docs_page, r_docs = project_docs_page(
        call, record, viewer, query=query, owner_user_id=target_user, offset=0, limit=per_plane_limit
    )
    designs_page, r_designs = project_designs_page(
        call, record, viewer, query=query, owner_user_id=target_user, offset=0, limit=per_plane_limit
    )
    methods_page, r_methods = project_methods_page(
        call, record, viewer, query=query, owner_user_id=target_user, offset=0, limit=per_plane_limit
    )
    refs.update(r_docs)
    refs.update(r_designs)
    refs.update(r_methods)
    kind_counts = {
        "docs": int(docs_page.get("total_all", docs_page.get("total", 0)) or 0),
        "designs": int(designs_page.get("total_all", designs_page.get("total", 0)) or 0),
        "methods": int(methods_page.get("total_all", methods_page.get("total", 0)) or 0),
    }
    combined = sorted(
        [*docs_page["items"], *designs_page["items"], *methods_page["items"]],
        key=lambda row: str(row.get("date") or ""),
        reverse=True,
    )
    total = int(docs_page["total"]) + int(designs_page["total"]) + int(methods_page["total"])
    page_items = combined[safe_offset : safe_offset + safe_limit]
    has_more = (safe_offset + len(page_items)) < total
    return (
        {
            "project_id": pid,
            "members": members,
            "selected_user": target_user,
            "items": page_items,
            "total": total,
            "kind_counts": kind_counts,
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": has_more,
        },
        refs,
    )


def project_docs_page(
    call: BrokerCall,
    record: dict[str, Any],
    viewer: str,
    *,
    query: str = "",
    resource_type: str = "",
    owner_user_id: str = "",
    include_archived: bool = False,
    offset: int = 0,
    limit: int = 30,
) -> tuple[dict[str, Any], dict[str, tuple[str, Any, Any]]]:
    pid = project_key(record)
    roles, is_project_maintainer = _build_project_roles(record, viewer)
    warnings: list[str] = []
    safe_offset = max(0, int(offset or 0))
    safe_limit = max(1, min(int(limit or 30), 100))
    result, hint = _call_project_web_resources(
        call,
        record,
        {
            "section": "docs",
            "query": query,
            "resource_type": resource_type,
            "owner_user_id": owner_user_id,
            "include_archived": include_archived,
            "offset": safe_offset,
            "limit": safe_limit,
            "rerank": "off",
        },
        warnings,
        "项目知识",
    )
    items, refs, _ = _project_resource_rows(
        pid, hint, viewer, is_project_maintainer, list(result.get("resources") or []), roles
    )
    total = int(result.get("total", len(items)) or 0)
    total_all = int(result.get("total_all", total) or 0)
    return (
        {
            "project_id": pid,
            "items": items,
            "total": total,
            "total_all": total_all,
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": bool(result.get("has_more", False)),
            "type_counts": dict(result.get("type_counts") or {}),
            "truncated": bool(result.get("documents_truncated", result.get("truncated", False))),
            "warnings": list(dict.fromkeys(warnings)),
        },
        refs,
    )


def project_designs_page(
    call: BrokerCall,
    record: dict[str, Any],
    viewer: str,
    *,
    query: str = "",
    context_filter: str = "",
    owner_user_id: str = "",
    include_archived: bool = False,
    offset: int = 0,
    limit: int = 30,
) -> tuple[dict[str, Any], dict[str, tuple[str, Any, Any]]]:
    pid = project_key(record)
    roles, is_project_maintainer = _build_project_roles(record, viewer)
    warnings: list[str] = []
    safe_offset = max(0, int(offset or 0))
    safe_limit = max(1, min(int(limit or 30), 100))
    result, hint = _call_project_web_resources(
        call,
        record,
        {
            "section": "designs",
            "query": query,
            "context_filter": context_filter,
            "owner_user_id": owner_user_id,
            "include_archived": include_archived,
            "offset": safe_offset,
            "limit": safe_limit,
            "rerank": "off",
        },
        warnings,
        "设计演进",
    )
    items, refs, design_aliases = _project_resource_rows(
        pid, hint, viewer, is_project_maintainer, list(result.get("resources") or []), roles
    )
    items_by_id = {item["id"]: item for item in items}
    plans = {
        identifier: aliases
        for identifier, aliases in design_aliases.items()
        if not items_by_id[identifier].get("snapshot")
        and not (items_by_id[identifier].get("feedback") or {}).get("archived")
    }
    plan_groups = {items_by_id[identifier].get("design_group") for identifier in plans}
    for identifier, aliases in design_aliases.items():
        item = items_by_id[identifier]
        if not item.get("snapshot") or item.get("documents") or item.get("design_group") in plan_groups:
            continue
        matches = [plan for plan, names in plans.items() if aliases & names]
        if len(matches) == 1:
            item["related_plan_id"] = matches[0]
    total = int(result.get("total", len(items)) or 0)
    total_all = int(result.get("total_all", total) or 0)
    return (
        {
            "project_id": pid,
            "items": items,
            "total": total,
            "total_all": total_all,
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": bool(result.get("has_more", False)),
            "context_counts": dict(result.get("context_counts") or {}),
            "truncated": bool(result.get("designs_truncated", result.get("truncated", False))),
            "warnings": list(dict.fromkeys(warnings)),
        },
        refs,
    )


def project_methods_page(
    call: BrokerCall,
    record: dict[str, Any],
    viewer: str,
    *,
    query: str = "",
    kind: str = "",
    mine_only: bool = False,
    owner_user_id: str = "",
    offset: int = 0,
    limit: int = 30,
) -> tuple[dict[str, Any], dict[str, tuple[str, Any, Any]]]:
    pid = project_key(record)
    roles, _ = _build_project_roles(record, viewer)
    warnings: list[str] = []
    safe_offset = max(0, int(offset or 0))
    safe_limit = max(1, min(int(limit or 30), 100))
    try:
        pb_res = call(
            "/playbooks/list",
            {
                "project_id": record["project_id"],
                "query": query,
                "kind": kind,
                "mine_only": mine_only,
                "owner_user_id": owner_user_id,
                "include_body": False,
                "include_archived": False,
                "offset": safe_offset,
                "limit": safe_limit,
            },
        )
    except Exception as exc:
        warnings.append(f"团队实战流程：{exc}")
        pb_res = {}
    if pb_res.get("status") != "ok":
        if not warnings:
            warnings.append("团队实战流程暂无可用结果")
        pb_res = {}
    items, refs = _project_playbook_rows(
        pid, viewer, list(pb_res.get("playbooks") or []), roles
    )
    total = int(pb_res.get("total", len(items)) or 0)
    total_all = int(pb_res.get("total_all", total) or 0)
    return (
        {
            "project_id": pid,
            "items": items,
            "total": total,
            "total_all": total_all,
            "confirmed_count": int(pb_res.get("confirmed_count", 0) or 0),
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": bool(pb_res.get("has_more", False)),
            "kind_counts": dict(pb_res.get("kind_counts") or {}),
            "warnings": list(dict.fromkeys(warnings)),
        },
        refs,
    )


def project_workspace_data(
    call: BrokerCall,
    record: dict[str, Any],
    viewer: str,
    query: str = "",
    *,
    include_playbook_bodies: bool = False,
) -> tuple[dict[str, Any], dict[str, tuple[str, Any, Any]]]:
    pid = project_key(record)
    items: dict[str, dict[str, Any]] = {}
    references: dict[str, tuple[str, Any, Any]] = {}
    warnings: list[str] = []
    roles, is_project_maintainer = _build_project_roles(record, viewer)

    workspaces = list(record.get("workspace_ids") or [])
    result, hint = _call_project_web_resources(
        call,
        record,
        {"query": query, "limit": 100, "rerank": "off"},
        warnings,
        "项目资料",
    )
    if result.get("documents_truncated", result.get("truncated")):
        warnings.append("项目知识仅展示首批结果，可用搜索关键词缩小范围")
    if result.get("designs_truncated", result.get("truncated")):
        warnings.append("设计演进仅展示首批结果，可用搜索关键词缩小范围")
    res_items, res_refs, design_aliases = _project_resource_rows(
        pid, hint, viewer, is_project_maintainer, list(result.get("resources") or []), roles
    )
    for item in res_items:
        items[item["id"]] = item
    references.update(res_refs)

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

    # v4: Public project work route retired; load MD-First Playbooks metadata (body fetched lazily on demand)
    try:
        pb_res = call(
            "/playbooks/list",
            {
                "project_id": record["project_id"],
                "query": query,
                "include_body": include_playbook_bodies,
                "include_archived": False,
            },
        )
    except Exception as exc:
        warnings.append(f"团队实战流程：{exc}")
        pb_res = {}
    if pb_res.get("status") == "ok":
        pb_items, pb_refs = _project_playbook_rows(
            pid, viewer, list(pb_res.get("playbooks") or []), roles
        )
        for item in pb_items:
            items[item["id"]] = item
        references.update(pb_refs)
    elif pb_res and pb_res.get("reason") != "insufficient_owner_specific_evidence":
        warnings.append("团队实战流程暂无可用结果")

    members = _format_members(roles)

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
