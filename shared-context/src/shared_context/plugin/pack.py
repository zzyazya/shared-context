from __future__ import annotations

import re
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
    if (
        isinstance(max_tokens, bool)
        or not isinstance(max_tokens, int)
        or max_tokens <= 0
    ):
        raise ValueError(
            "context_pack_max_tokens_positive_integer_required"
        )
    local_file_references = local_file_references or []
    budgeted_loaded, budgeted_skipped, trimmed = apply_token_budget(loaded, skipped, max_tokens)
    pack = render_pack(task, budgeted_loaded, budgeted_skipped, scope, trimmed, local_file_references)
    if max_tokens > 0 and estimate_tokens(pack) > max_tokens:
        (
            budgeted_loaded,
            budgeted_skipped,
            trimmed,
            pack,
        ) = fit_compact_pack_to_budget(
            task,
            budgeted_loaded,
            budgeted_skipped,
            scope,
            trimmed,
            local_file_references,
            max_tokens,
        )
    return {
        "status": "ok",
        "pack": pack,
        "loaded_resources": [
            {
                "resource_id": resource.resource_id,
                "title": resource.title,
                "loaded_mode": result.loaded_mode,
                "content_hash": result.content_hash or resource.source.last_known_hash,
                "source_boundary": result.source_boundary,
                "trimmed": any(item["resource_id"] == resource.resource_id for item in trimmed),
                "source_complete": result.source_complete,
                "source_response_content_complete": result.content_complete,
                "content_complete": result.content_complete
                and not any(
                    item["resource_id"] == resource.resource_id
                    for item in trimmed
                ),
                "at_source_end": result.at_source_end,
                "start_line": result.start_line,
                "end_line": result.end_line,
                "total_lines": result.total_lines,
                "next_start_line": result.next_start_line,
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
            "full_text 可能只是受单次响应预算约束的一页；必须依据 content_complete/at_source_end/next_start_line 判断是否续读。",
        ],
        "must_not_claim": [
            f"不要声称已读取 {item.get('resource_id')} 的原文。"
            for item in budgeted_skipped
        ] + [
            f"不要声称 shared-context 已读取 {item.get('resource_id')} 的原文；请先用本地文件工具读取 {item.get('local_relative_path') or item.get('path_display')}。"
            for item in local_file_references
        ] + [
            f"不要声称已完整读取 {resource.resource_id} 的原文；当前 Context Pack 只包含第 {result.start_line}-{result.end_line} 行页面，下一页从第 {result.next_start_line} 行开始。"
            for resource, result in budgeted_loaded
            if result.loaded_mode == "full_text"
            and not result.content_complete
            and result.next_start_line > 0
        ] + [
            f"不要声称 Context Pack 含有 {item.get('resource_id')} 的完整正文；内容已受 max_tokens 裁剪。"
            for item in trimmed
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
        result_trimmed = any(
            item.get("resource_id") == resource.resource_id
            for item in trimmed
        )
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
                (
                    f"- 页面范围：{result.start_line}-{result.end_line} / {result.total_lines} 行；"
                    + (
                        "本次响应包含整份源文件"
                        if result.content_complete and not result_trimmed
                        else f"本次仅为一页，下一页从 {result.next_start_line or '源文件末尾'} 开始"
                    )
                    if result.loaded_mode == "full_text"
                    else ""
                ),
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
                f"- {item.get('title')}（{item.get('resource_id')}）：{item.get('local_relative_path') or item.get('path_display')}"
            )
    lines.extend(["", "## 未加载资源"])
    if not skipped:
        lines.append("无。")
    else:
        for item in skipped:
            lines.append(f"- {item.get('resource_id')}：{item.get('reason')}")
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
            "- full_text 页面只有 content_complete=true 时，单次响应才包含整份源文件；否则必须沿 next_start_line 连续读取，不能把页面结尾当作原文结尾。",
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
        clipped = clip_to_estimated_tokens(content, max(0, remaining - 16))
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
    # A deterministic conservative estimator: CJK/full-width characters are
    # approximately one token each, while ASCII runs average four characters.
    # This is materially safer than applying the ASCII ratio to Chinese text.
    cjk = sum(1 for char in text if _is_cjk(char))
    non_cjk = len(text) - cjk
    return max(1, cjk + (non_cjk + 3) // 4)


_TRIM_NOTICE = "[shared-context: 内容因 max_tokens 限制已裁剪。]"
_CJK = re.compile(
    r"[\u2e80-\u2fff\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf"
    r"\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]"
)


def _is_cjk(char: str) -> bool:
    return _CJK.fullmatch(char) is not None


def clip_to_estimated_tokens(text: str, max_tokens: int) -> str:
    if max_tokens <= 0 or not text:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text.rstrip()
    low = 0
    high = len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(text[:middle]) <= max_tokens:
            low = middle
        else:
            high = middle - 1
    return text[:low].rstrip()


def fit_compact_pack_to_budget(
    task: str,
    loaded: list[tuple[ResourceManifest, ReadResult]],
    skipped: list[dict],
    scope: str,
    trimmed: list[dict],
    local_file_references: list[dict],
    max_tokens: int,
) -> tuple[
    list[tuple[ResourceManifest, ReadResult]],
    list[dict],
    list[dict],
    str,
]:
    """Fit content and its structured claims into one hard envelope.

    Resources whose minimum intact heading plus trim notice cannot fit are
    downgraded to ``skipped`` before rendering.  Presentation text is never
    chopped independently of ``loaded_resources``.
    """

    del scope
    compact_skipped = [dict(item) for item in skipped]
    original_trimmed = {
        str(item.get("resource_id", "")): dict(item)
        for item in trimmed
    }
    retained = list(loaded)

    def minimum_loaded() -> list[tuple[ResourceManifest, ReadResult]]:
        return [
            (
                resource,
                replace(
                    result,
                    content=_TRIM_NOTICE,
                    reason=_trimmed_reason(result.reason),
                ),
            )
            for resource, result in retained
        ]

    # Drop whole resources until every remaining loaded claim has an intact
    # metadata heading and an explicit trim notice inside the budget.
    while retained:
        minimum = minimum_loaded()
        minimum_pack = render_compact_pack(
            task,
            minimum,
            compact_skipped,
            [
                _trimmed_projection(resource, result, _TRIM_NOTICE)
                for resource, result in retained
            ],
            local_file_references,
        )
        if estimate_tokens(minimum_pack) <= max_tokens:
            break
        resource, _result = retained.pop()
        original_trimmed.pop(resource.resource_id, None)
        compact_skipped.append(
            {
                "resource_id": resource.resource_id,
                "reason": "max_tokens_metadata_exceeded",
                "fallback": "authorized_but_not_included",
            }
        )

    if not retained:
        pack = render_compact_pack(
            task,
            [],
            compact_skipped,
            [],
            local_file_references,
        )
        if estimate_tokens(pack) > max_tokens:
            pack = minimal_closed_context_pack(max_tokens)
        return [], compact_skipped, [], pack

    compact_loaded = minimum_loaded()
    trimmed_by_id: dict[str, dict] = {
        resource.resource_id: dict(
            original_trimmed.get(resource.resource_id)
            or _trimmed_projection(resource, result, _TRIM_NOTICE)
        )
        for resource, result in retained
    }
    for index, (resource, original_result) in enumerate(retained):
        original_content = original_result.content.rstrip()
        if original_content.endswith(_TRIM_NOTICE):
            original_content = original_content[
                : -len(_TRIM_NOTICE)
            ].rstrip()
        pretrimmed = resource.resource_id in original_trimmed
        full_result = replace(
            original_result,
            content=original_content,
        )
        full_candidate = list(compact_loaded)
        full_candidate[index] = (resource, full_result)
        full_trimmed = dict(trimmed_by_id)
        if not pretrimmed:
            full_trimmed.pop(resource.resource_id, None)
        full_pack = render_compact_pack(
            task,
            full_candidate,
            compact_skipped,
            list(full_trimmed.values()),
            local_file_references,
        )
        if not pretrimmed and estimate_tokens(full_pack) <= max_tokens:
            compact_loaded = full_candidate
            trimmed_by_id = full_trimmed
            continue

        low = 0
        high = len(original_content)
        best_content = _TRIM_NOTICE
        while low <= high:
            middle = (low + high) // 2
            prefix = original_content[:middle].rstrip()
            content = (
                (prefix + "\n\n" if prefix else "") + _TRIM_NOTICE
            )
            candidate = list(compact_loaded)
            candidate[index] = (
                resource,
                replace(
                    original_result,
                    content=content,
                    reason=_trimmed_reason(original_result.reason),
                ),
            )
            current_trimmed = _trimmed_projection(
                resource,
                original_result,
                content,
            )
            if pretrimmed:
                current_trimmed["original_estimated_tokens"] = int(
                    original_trimmed[resource.resource_id][
                        "original_estimated_tokens"
                    ]
                )
            candidate_trimmed = {
                **trimmed_by_id,
                resource.resource_id: current_trimmed,
            }
            rendered = render_compact_pack(
                task,
                candidate,
                compact_skipped,
                list(candidate_trimmed.values()),
                local_file_references,
            )
            if estimate_tokens(rendered) <= max_tokens:
                best_content = content
                low = middle + 1
            else:
                high = middle - 1
        compact_loaded[index] = (
            resource,
            replace(
                original_result,
                content=best_content,
                reason=_trimmed_reason(original_result.reason),
            ),
        )
        retained_trimmed = _trimmed_projection(
            resource,
            original_result,
            best_content,
        )
        if pretrimmed:
            retained_trimmed["original_estimated_tokens"] = int(
                original_trimmed[resource.resource_id][
                    "original_estimated_tokens"
                ]
            )
        trimmed_by_id[resource.resource_id] = retained_trimmed

    pack = render_compact_pack(
        task,
        compact_loaded,
        compact_skipped,
        list(trimmed_by_id.values()),
        local_file_references,
    )
    if estimate_tokens(pack) > max_tokens:
        raise RuntimeError("context_pack_budget_invariant_failed")
    return (
        compact_loaded,
        compact_skipped,
        list(trimmed_by_id.values()),
        pack,
    )


def _trimmed_reason(reason: str) -> str:
    value = str(reason or "")
    if "trimmed_by_max_tokens" in value:
        return value
    return (value + "; " if value else "") + "trimmed_by_max_tokens"


def _trimmed_projection(
    resource: ResourceManifest,
    result: ReadResult,
    included_content: str,
) -> dict:
    original = result.content.rstrip()
    if original.endswith(_TRIM_NOTICE):
        original = original[: -len(_TRIM_NOTICE)].rstrip()
    return {
        "resource_id": resource.resource_id,
        "reason": "trimmed_by_max_tokens",
        "original_estimated_tokens": estimate_tokens(original),
        "included_estimated_tokens": estimate_tokens(included_content),
    }


def minimal_closed_context_pack(max_tokens: int) -> str:
    """Return a parseable empty Context Pack for an extreme positive budget."""

    descriptive = "# Context Pack\n无正文。\n"
    if estimate_tokens(descriptive) <= max_tokens:
        return descriptive
    empty_json = "[]\n"
    if estimate_tokens(empty_json) <= max_tokens:
        return empty_json
    return ""


def render_compact_pack(
    task: str,
    loaded: list[tuple[ResourceManifest, ReadResult]],
    skipped: list[dict],
    trimmed: list[dict],
    local_file_references: list[dict],
) -> str:
    lines = ["# Context Pack", f"任务：{task or '当前任务'}"]
    for resource, result in loaded:
        lines.extend(
            [
                "",
                f"## {resource.title} ({resource.resource_id})",
                result.content.rstrip(),
            ]
        )
    if local_file_references:
        lines.extend(
            [
                "",
                "本地文件："
                + "；".join(
                    str(item.get("local_relative_path") or item.get("path_display") or item.get("resource_id"))
                    for item in local_file_references
                ),
            ]
        )
    if skipped:
        lines.extend(
            [
                "",
                "未加载："
                + "；".join(
                    f"{item.get('resource_id')}({item.get('reason')})"
                    for item in skipped
                ),
            ]
        )
    if trimmed:
        lines.extend(["", "说明：内容因 max_tokens 限制已裁剪。"])
    return "\n".join(lines).rstrip() + "\n"
