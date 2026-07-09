from __future__ import annotations

from dataclasses import replace

from ..contracts.models import ReadResult, ResourceManifest
from ..contracts.utils import now_iso


def build_context_pack(
    task: str,
    loaded: list[tuple[ResourceManifest, ReadResult]],
    skipped: list[dict],
    scope: str = "workspace",
    max_tokens: int = 6000,
    local_file_references: list[dict] | None = None,
) -> dict:
    local_file_references = local_file_references or []
    budgeted_loaded, budgeted_skipped, trimmed = apply_token_budget(loaded, skipped, max_tokens)
    pack = render_pack(task, budgeted_loaded, budgeted_skipped, scope, trimmed, local_file_references)
    return {
        "status": "ok",
        "pack": pack,
        "loaded_resources": [
            {
                "resource_id": resource.resource_id,
                "id": resource.resource_id,
                "title": resource.title,
                "loaded_mode": result.loaded_mode,
                "content_hash": result.content_hash or resource.source.last_known_hash,
                "source_boundary": result.source_boundary,
                "trimmed": any(item["resource_id"] == resource.resource_id for item in trimmed),
            }
            for resource, result in budgeted_loaded
        ],
        "local_file_references": local_file_references,
        "skipped_resources": budgeted_skipped,
        "trimmed_resources": trimmed,
        "max_tokens": max_tokens,
        "estimated_tokens": estimate_tokens(pack),
        "usage_instructions": [
            "把 loaded_resources 中的内容作为本轮任务上下文使用。",
            "local_file_references 是当前工作区本地文件；shared-context 没有读取正文，Agent 应使用原生文件搜索、读取和编辑工具处理。",
            "如果上下文之间或与当前工作区文件冲突，先指出冲突，再按当前工作区事实来源处理。",
            "个人能力资源只能作为建议或方法，不要直接提升为项目强制规范。",
        ],
        "must_not_claim": [
            f"不要声称已读取 {item.get('resource_id') or item.get('id')} 的原文。"
            for item in budgeted_skipped
        ] + [
            f"不要声称 shared-context 已读取 {item.get('resource_id') or item.get('id')} 的原文；请先用本地文件工具读取 {item.get('local_relative_path') or item.get('path_display')}。"
            for item in local_file_references
        ],
        "resource_boundaries": [
            {
                "scope": "current_workspace",
                "rule": "当前工作区文件由 Agent 原生本地文件工具读取和编辑；shared-context 只返回路径引用、摘要索引和资源边界，不替代本地文件工具。",
            },
            {
                "scope": "team_or_teammate_resource",
                "rule": "团队资源和同事本机资源必须继续通过 shared-context MCP / Sidecar / Broker 访问，不能根据展示路径绕过权限。",
            },
            {
                "scope": "skipped_resource",
                "rule": "skipped resource 没有被读取；只能说明未读取原因，不能推断正文。",
            },
        ],
        "allowed_next_actions": ["use_local_file_search_or_read", "inspect_context_resource", "request_context_access", "get_context_pack"],
        "next_step_hint": "先用本地文件工具读取 local_file_references；基于 loaded_resources 继续处理远端或授权摘要资源；若关键资源被跳过，先向用户说明跳过原因。",
    }


def render_pack(
    task: str,
    loaded: list[tuple[ResourceManifest, ReadResult]],
    skipped: list[dict],
    scope: str,
    trimmed: list[dict] | None = None,
    local_file_references: list[dict] | None = None,
) -> str:
    trimmed = trimmed or []
    local_file_references = local_file_references or []
    lines: list[str] = [
        "# Context Pack",
        "",
        "## 当前任务",
        task or "当前任务",
        "",
        "## 加载说明",
        f"- 生成时间：{now_iso()}",
        f"- 加载范围：{scope}",
        f"- 已加载资源数量：{len(loaded)}",
        f"- 未加载资源数量：{len(skipped)}",
        "",
        "## 已加载上下文",
    ]
    if not loaded:
        lines.append("本次没有加载任何资源正文。")
    for index, (resource, result) in enumerate(loaded, start=1):
        lines.extend(
            [
                "",
                f"### {index}. {resource.title}",
                f"- Resource ID：{resource.resource_id}",
                f"- 类型：{resource.resource_type}",
                f"- Owner：{resource.owner_user_id}",
                f"- 来源边界：{result.source_boundary}",
                f"- 加载方式：{result.loaded_mode}",
                f"- Hash：{result.content_hash or resource.source.last_known_hash}",
                f"- 读取说明：{result.reason}" if result.reason else "",
                "",
                result.content.rstrip(),
            ]
        )
    lines.extend(["", "## 本地文件引用"])
    if not local_file_references:
        lines.append("无。")
    else:
        lines.append("以下资源位于当前工作区，shared-context 只提供路径引用；请使用 Agent 原生文件工具读取、搜索和编辑。")
        for item in local_file_references:
            lines.append(
                f"- {item.get('title')}（{item.get('resource_id') or item.get('id')}）：{item.get('local_relative_path') or item.get('path_display')}"
            )
    lines.extend(["", "## 未加载资源"])
    if not skipped:
        lines.append("无。")
    else:
        for item in skipped:
            lines.append(f"- {item.get('resource_id') or item.get('id')}：{item.get('reason')}")
    if trimmed:
        lines.extend(["", "## 裁剪说明"])
        for item in trimmed:
            lines.append(
                f"- {item['resource_id']}：因 max_tokens 限制裁剪，原估算 {item['original_estimated_tokens']} tokens，保留 {item['included_estimated_tokens']} tokens。"
            )
    lines.extend(
        [
            "",
            "## 使用要求",
            "- 不要声称读取了未加载资源的原文。",
            "- 不要声称 shared-context 已读取本地文件引用的原文；先用本地文件工具读取。",
            "- 不要把个人能力资源当成项目强制规范。",
            "- 跨团队或同事资源必须继续通过 shared-context 读取。",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def apply_token_budget(
    loaded: list[tuple[ResourceManifest, ReadResult]],
    skipped: list[dict],
    max_tokens: int,
) -> tuple[list[tuple[ResourceManifest, ReadResult]], list[dict], list[dict]]:
    if max_tokens <= 0:
        return [], [
            *skipped,
            *[
                {
                    "resource_id": resource.resource_id,
                    "reason": "max_tokens_exceeded",
                    "fallback": "authorized_but_not_included",
                }
                for resource, _result in loaded
            ],
        ], []
    remaining = max_tokens
    budgeted_loaded: list[tuple[ResourceManifest, ReadResult]] = []
    budgeted_skipped = list(skipped)
    trimmed: list[dict] = []
    for resource, result in loaded:
        metadata_tokens = 40
        if remaining <= metadata_tokens:
            budgeted_skipped.append(
                {
                    "resource_id": resource.resource_id,
                    "reason": "max_tokens_exceeded",
                    "fallback": "authorized_but_not_included",
                }
            )
            continue
        remaining -= metadata_tokens
        content = result.content.rstrip()
        content_tokens = estimate_tokens(content)
        if content_tokens <= remaining:
            budgeted_loaded.append((resource, result))
            remaining -= content_tokens
            continue
        allowed_chars = max(0, remaining * 4)
        clipped = content[:allowed_chars].rstrip()
        reason = result.reason or ""
        reason = (reason + "; " if reason else "") + "trimmed_by_max_tokens"
        clipped_result = replace(
            result,
            content=clipped + "\n\n[shared-context: 内容因 max_tokens 限制已裁剪。]",
            reason=reason,
        )
        budgeted_loaded.append((resource, clipped_result))
        trimmed.append(
            {
                "resource_id": resource.resource_id,
                "reason": "trimmed_by_max_tokens",
                "original_estimated_tokens": content_tokens,
                "included_estimated_tokens": estimate_tokens(clipped_result.content),
            }
        )
        remaining = 0
    return budgeted_loaded, budgeted_skipped, trimmed


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)
