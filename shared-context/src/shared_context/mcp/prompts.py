"""Native MCP Prompts (slash-command menu) for shared-context.

Registers 6 high-frequency scenario prompts so teammates opening a fresh chat
window can type ``/`` in Claude Code, Cursor, Codex, or Antigravity to discover
and launch core capabilities with zero memorization.
"""

from __future__ import annotations

from typing import Any


MCP_PROMPT_NAMES: tuple[str, ...] = (
    "help",
    "brief",
    "roleplay",
    "workflows",
    "conflict",
    "handoff",
)


def prompt_help(topic: str = "all") -> str:
    clean = str(topic or "all").strip() or "all"
    return (
        f"请先调用 shared_context_help(action='overview', topic='{clean}')，"
        "然后用简洁清晰、面向人的方式告诉我：\n"
        "1. shared-context 目前支持哪些核心玩法与快捷 `/` 命令；\n"
        "2. 我当前的账号绑定、项目共享与服务状态；\n"
        "3. 基于我当前状态，最推荐马上试的 3 个操作（如果我遇到换号、缓存或同步问题，也告诉我怎么一步处理）。"
    )


def prompt_brief(module_or_topic: str = "") -> str:
    clean = str(module_or_topic or "").strip()
    if clean:
        return (
            f"请调用 get_module_brief(module_or_topic='{clean}', include_methods=True)，"
            f"为我生成一份清晰、可直接上手的《{clean} 模块接手简报》，"
            "重点列出必守规则、设计演进背景与同事沉淀的实战工作流。"
        )
    return (
        "请先向我确认要接手或了解哪个模块/主题（或结合当前目录自动判断），"
        "然后调用 get_module_brief 生成一页《模块接手简报》（聚合项目规则、设计演进与同事工作流）。"
    )


def prompt_roleplay(colleague: str = "", topic: str = "") -> str:
    who = str(colleague or "").strip()
    what = str(topic or "").strip()
    if who:
        focus_part = f"，重点针对「{what}」" if what else ""
        return (
            f"请先通过 consult_context(goal='{what or who + '的评审方法和工作流'}', domains=['team_methods']) "
            f"或 manage_my_methods(action='search', text='{who}') 检索同事「{who}」已分享的方法、评审标尺与工作流，"
            f"阅读完整内容后，以「{who}」的专业视角和判断框架帮我评审/提建议{focus_part}。"
            "若未查到该同事公开方法，请直接告诉我并展示本项目已有哪些同事分享了可复用的方法。"
        )
    return (
        "我想请团队里某位同事的 AI 分身帮我审方案或给建议。"
        "请先调用 manage_my_methods(action='search', text='') 查看当前项目有哪些同事分享了方法/工作流，"
        "列出可供选择的同事与擅长方向让我挑选。"
    )


def prompt_workflows(task: str = "") -> str:
    clean = str(task or "").strip()
    if clean:
        return (
            f"请调用 consult_context(goal='{clean}', domains=['team_methods', 'project_rules'])，"
            "帮我找出团队同事已经跑通的相关实战工作流（Playbooks）和必守规范。"
            "先用简洁列表展示候选流程（附作者与涉及工具/Skill），若最匹配一条则直接 read_context 读取步骤并带我执行。"
        )
    return (
        "请调用 manage_my_methods(action='search', text='') 列出当前项目里团队已沉淀的实战工作流（Playbooks），"
        "按适用场景简要归类，问我想直接按哪一条开干。"
    )


def prompt_conflict(target_files: str = "") -> str:
    clean = str(target_files or "").strip()
    if clean:
        return (
            f"请调用 review_conflicts(action='check', target_files={[p.strip() for p in clean.split(',') if p.strip()]!r})，"
            "检查这些文件（含同项目关联仓与 Excel 配置表）当前是否有同事也在修改或存在远端漂移。"
            "若命中高风险重叠，直接按规则发起提前冲突预审并给我合并建议。"
        )
    return (
        "请调用 review_conflicts(action='check', include_related_repos=True)，"
        "检查我当前未提交的代码和配置表改动是否与同事撞车，并汇总风险与建议动作。"
    )


def prompt_handoff(recipient: str = "", summary: str = "") -> str:
    who = str(recipient or "").strip()
    desc = str(summary or "").strip()
    parts: list[str] = []
    if who:
        parts.append(f"收件人：{who}")
    if desc:
        parts.append(f"交接说明：{desc}")
    hint = ("（" + "；".join(parts) + "）") if parts else ""
    return (
        f"请帮我把当前本地改动或问题整理并交接给同事{hint}。"
        "如信息还缺收件人或期望对方做什么，先向我简洁确认一次；"
        "确认后调用 handoff_work_intent(action='handoff', include_local_changes='auto', ...) "
        "自动附带真实代码 Diff / Excel 变更包投递给对方。"
    )


def register_mcp_prompts(server: Any) -> list[str]:
    """Register all 6 consumer slash-command prompts on an MCPServer instance."""

    from mcp.server.mcpserver.prompts import Prompt

    specs = (
        (
            "help",
            "共享上下文：能干什么 & 换号/排障",
            "查看 shared-context 全部能力、本机状态、缓存路径，或安全换号/清理本地缓存。",
            prompt_help,
        ),
        (
            "brief",
            "共享上下文：模块一页接手简报",
            "聚合指定模块的必守项目规则、设计演进与同事实战工作流，快速上手。",
            prompt_brief,
        ),
        (
            "roleplay",
            "共享上下文：请同事分身审方案",
            "复用某位同事已分享的判断框架、评审标尺与工作流视角来评审方案或代码。",
            prompt_roleplay,
        ),
        (
            "workflows",
            "共享上下文：找团队现成工作流",
            "按当前任务检索同事跑通的 Skill/工具链实战操作流（Playbooks）并照步执行。",
            prompt_workflows,
        ),
        (
            "conflict",
            "共享上下文：提前撞车与 Excel 预审",
            "零提交检查当前代码与 Excel 配置表是否和同事撞车，并一键打包预审。",
            prompt_conflict,
        ),
        (
            "handoff",
            "共享上下文：打包改动交接给同事",
            "把当前未提交代码 Diff、Excel 变更或诊断结论打成变更包投递给同事 AI 接力。",
            prompt_handoff,
        ),
    )

    registered: list[str] = []
    for name, title, description, fn in specs:
        server.add_prompt(
            Prompt.from_function(
                fn,
                name=name,
                title=title,
                description=description,
            )
        )
        registered.append(name)
    return registered
