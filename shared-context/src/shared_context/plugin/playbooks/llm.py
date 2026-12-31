"""Single-pass structured LLM distiller for v4 Workflow Playbooks.

Enforces the anti-fluff Non-Generic Test:
A playbook is only created or updated if it carries concrete, actionable
project anchors (specific Skills/Rules, Unity/MCP tools, commands, file
patterns, or concrete pitfalls) that genuinely save another colleague's AI
from trial-and-error. Generic LLM platitudes are strictly skipped.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
import re
from typing import Any, Callable, Mapping, Sequence
from urllib import request
from urllib.error import HTTPError, URLError

from ...contracts.llm_transport import (
    codex_cli_failure_code,
    compact_json,
    compose_cached_system_prompt,
    http_llm_headers,
    invoke_codex_cli_structured_json,
    maybe_attach_prompt_cache_key,
    request_structured_json,
)
from ...contracts.playbooks import (
    PLAYBOOK_KINDS,
    PLAYBOOK_LIFECYCLE_STAGES,
    SessionWorkflowTrace,
)
from ...contracts.structured_outputs import (
    StructuredOutputError,
    array_schema,
    prepare_structured_body,
    strict_object,
    strict_response_format,
    string_array_schema,
    string_schema,
    structured_api_url,
)
from ..llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    active_llm_timeout,
    assert_llm_start_window,
    charge_active_llm_call,
    llm_provider_slot,
)
from ..plugin_llm import PluginLLMError, load_plugin_llm_config


PlaybookLLMCallable = Callable[[dict[str, Any]], dict[str, Any]]
PLAYBOOK_DISTILL_TASK = "distill_workflow_playbook.v1"
PLAYBOOK_BATCH_DISTILL_TASK = "distill_workflow_playbooks_batch.v2"
PLAYBOOK_DISTILL_MAX_TOKENS = 2400
PLAYBOOK_BATCH_MAX_TOKENS = 4200

_TOOL_ARG_ID_RE = re.compile(r"\b(?:docId|id|issue|commit|rev)=\S+", re.IGNORECASE)
_QUOTED_PATH_RE = re.compile(r"['\"][^'\"]{12,}['\"]")


def _normalize_tool_family(raw: str) -> str:
    text = " ".join(str(raw or "").split()).strip()
    if not text:
        return ""
    if text.startswith("cmd:"):
        body = text[4:].strip()
        body = _TOOL_ARG_ID_RE.sub("", body)
        body = _QUOTED_PATH_RE.sub("<path>", body)
        parts = body.split()
        # Keep executable + key script/subcommand (first 3-4 stable tokens)
        if parts and parts[0].casefold() in {"python", "python3", "python3.13", "py", "node", "luajit.exe", "lua.exe"}:
            kept: list[str] = [parts[0]]
            skip_next = False
            for p in parts[1:]:
                if skip_next:
                    skip_next = False
                    continue
                if p in {"-X", "-3"}:
                    if p == "-X":
                        skip_next = True
                    continue
                if p.startswith("-") and p not in {"-m", "-p"}:
                    continue
                kept.append(p)
                if len(kept) >= 3:
                    break
            return "cmd:" + " ".join(kept)
        if parts and parts[0].casefold() == "popo-cli":
            return "cmd:" + " ".join(parts[:3])
        if parts and parts[0].casefold() == "git":
            sub = next((p for p in parts[1:] if not p.startswith("-") and "/" not in p and "\\" not in p and p != "."), "")
            return f"cmd:git {sub}".strip()
        return "cmd:" + " ".join(parts[:3])
    return text[:80]


def summarize_cross_session_recurrence(
    traces: Sequence[SessionWorkflowTrace],
) -> dict[str, Any]:
    """Deterministically mine habits that recur across >=2 distinct sessions."""

    skill_sessions: Counter[str] = Counter()
    tool_sessions: Counter[str] = Counter()
    pattern_sessions: Counter[str] = Counter()

    for tr in traces:
        for s in {str(x).strip() for x in tr.skills_and_rules_read if str(x).strip()}:
            skill_sessions[s] += 1
        for t in {_normalize_tool_family(x) for x in tr.tools_invoked if _normalize_tool_family(x)}:
            tool_sessions[t] += 1
        for p in {str(x).strip() for x in tr.touched_patterns if str(x).strip()}:
            pattern_sessions[p] += 1

    return {
        "session_count": len(traces),
        "recurring_skills_2plus": [
            {"skill": k, "sessions": v}
            for k, v in skill_sessions.most_common(20)
            if v >= 2
        ],
        "recurring_tools_2plus": [
            {"tool": k, "sessions": v}
            for k, v in tool_sessions.most_common(20)
            if v >= 2
        ],
        "recurring_patterns_2plus": [
            {"pattern": k, "sessions": v}
            for k, v in pattern_sessions.most_common(16)
            if v >= 2
        ],
        "all_skills_top": [
            {"skill": k, "sessions": v}
            for k, v in skill_sessions.most_common(20)
        ],
    }


PLAYBOOK_BATCH_SYSTEM_PROMPT = (
    "你是 shared-context 的【团队跨会话人机协作习惯提炼器】。\n"
    "你的读者是下一位接手同类工作的同事的 AI（程序、策划、美术或刚入职新人），"
    "目的是让同事的 AI 抄作业：学会这位作者平时是怎么拆任务、引哪几个核心 Skill/Rule、"
    "用哪些项目工具链、怎样跟 AI 对齐方案、实现期给 AI 提哪些固定硬要求、写完怎么审校/打日志/验收交付。\n\n"
    "【最核心原则：锁定“中层黄金粒度”——严防太空，也严防太细！】\n"
    "请严格区分三层信息，只保留第 ② 层：\n"
    "  ❌ 第 ① 层（太空 / 通用废话 — 严禁）：\n"
    "     任何大模型本来就会的正确废话（如‘先调研再开发’‘确认需求边界’‘写完要测试’‘保持代码整洁’）。\n"
    "  ❌ 第 ③ 层（太细 / 单次功能规格 — 严禁）：\n"
    "     某一个具体需求、玩法、怪物、词缀或 Bug 的业务规则、数值参数或一次性实现细节"
    "（例如‘收纳大师 1017 背包槽位与 0/2 倍率’‘Running Man 1016 攻击无效伤害归零’‘人偶连弩 9081003 高度差 0.6m’‘后室宝箱 1005 偏移 0.23’）。\n"
    "     这些单功能信息已经归属「设计演进 / OpenSpec」，**绝对不要把单次需求名、具体单号或具体业务参数写成 Playbook 的标题或主体**！\n"
    "  ✅ 第 ② 层（目标黄金层：可跨需求复用的「人机协作套路 & 项目操作习惯」）：\n"
    "     比较这位作者的【多条不同会话】，把【换一个完全不同的新需求时依然照样成立】的固定套路提炼出来！\n"
    "     重点提炼以下 4 类高复用干货：\n"
    "     1. **需求输入与方案对齐套路**：作者通常从哪喂需求（如 POPO 云文档 `popo-doc` / 竞品调研 / 协作单），如何先让 AI 读项目底座文档写落地方案并和人对齐什么细节；\n"
    "     2. **高价值 Skill/Rule 与工具链组合**：面对项目几百个 Skill，作者在哪些阶段固定加载哪几个核心 Skill/Rule（优先采信 `cross_session_recurrence` 中跨 >=2 条会话出现的 Skill/工具），按什么顺序调 MCP / Unity 工具 / 导表脚本 / 日志工具；\n"
    "     3. **实现期对 AI 的固定指令与避坑红线**：从 `user_directives` 与 `human_corrections` 中提炼作者反复要求 AI 遵守的习惯（如并发边界隔离、共享配置表防覆盖合并、复用已有表现/框架、出错先核对自身传参再怀疑公共模块）；\n"
    "     4. **收尾审校、日志与验收交付习惯**：功能做完后作者固定要求 AI 走哪些收尾动作（如按指定 code-review 规则文件逐条自查、按项目规范加门控日志并用日志工具排查、跑哪些本地单测/语法检查/Unity MCP 验收，或策划如何调优表现并交付给程序）。\n\n"
    "【硬性输出规则】\n"
    "- 标题与正文**严禁出现具体单次需求/功能/怪物/词缀名或单号 ID**（如禁止在标题里写具体工单号或单个玩法名）；如需举例，最多在括号里用一句泛化描述（如‘如共享配置表按 ID 合并’），绝不展开具体业务逻辑。\n"
    "- 一批多条会话合并提炼，**总共只输出 1~3 张**最核心、跨任务可复用的 Playbook（绝不 1 条会话产 1 张卡！）。\n"
    "- 优先输出 `kind='workflow'`（按人机协作阶段串联的端到端套路）；如果有跨会话反复出现的独立避坑硬约束、已验证解决的工具链踩坑（`resolved_pitfalls` / `error_signatures`）或评审标尺，可额外输出 1 张极短的 `guardrail` 或 `lens`，并在 `error_signatures` 填入对应脱敏报错指纹（无则留空数组）。\n"
    "- 如果某条与 `existing_playbooks` 属于同一类可复用套路且补充了新 Skill/工具/要求，输出 `action='update'` 并填 `target_playbook_id`；否则输出 `action='create'`。\n"
    "- **【增量合并铁律（严禁覆盖丢失）】**：当 `action='update'` 时，你必须以 `existing_playbooks` 中对应条目的完整 `body`、`skills_used`、`tools_used`、`triggers` 为底稿做**只增不删的融合增补**！严禁只根据本批新会话重写正文、严禁丢弃原卡片中已沉淀的 Skill/Rule/工具链/验收步骤（例如原卡片里的 code-review 规则或单测命令即使本批会话没出现也必须完整保留）。若本批会话没有补充真正有价值的新共性，直接跳过、不要输出冗余的 update；对 `status='confirmed'`（人工已确认）的卡片尤其保守，尽量保持原标题和既有骨架不变。\n"
    "- **跨机自包含要求**：流程永远在消费方（同事 B）自己的电脑上执行，同事可能未安装作者本机的全局 Skill/插件或本地版本略旧；凡引用非仓库内置的全局 Skill、工具或外部网页，必须把最关键的命令模板、调用顺序、稳定网址入口或核心避坑要点直接写进正文，绝不只甩一个文件路径。\n"
    "- 严禁包含本机绝对路径（C:\\、F:\\、/Users/）、本机临时下载文件路径、密钥/Token 或大段源码。\n"
    "- 正文用紧凑、直接、面向 AI 可执行的 Markdown（每张 400~1200 字为佳，按阶段分节，绝不凑废话）。只输出严格 JSON。"
)


def playbook_batch_distill_schema() -> dict[str, Any]:
    item_schema = strict_object(
        {
            "action": string_schema(enum=["create", "update"]),
            "target_playbook_id": string_schema(),
            "grounding_check": strict_object(
                {
                    "concrete_anchors": string_array_schema(),
                    "why_non_generic": string_schema(),
                    "why_reusable_across_tasks": string_schema(),
                }
            ),
            "kind": string_schema(enum=list(PLAYBOOK_KINDS)),
            "lifecycle_stage": string_schema(enum=list(PLAYBOOK_LIFECYCLE_STAGES)),
            "title": string_schema(),
            "summary": string_schema(),
            "triggers": string_array_schema(),
            "tools_used": string_array_schema(),
            "skills_used": string_array_schema(),
            "touched_patterns": string_array_schema(),
            "error_signatures": string_array_schema(),
            "body_markdown": string_schema(),
        }
    )
    return strict_object(
        {
            "playbooks": array_schema(item_schema),
            "skipped_reasons": string_array_schema(),
        }
    )

PLAYBOOK_DISTILL_SYSTEM_PROMPT = (
    "你是 shared-context 的团队实战工作流提炼器。"
    "你的读者不是为了做人物画像，而是【下一位接手类似任务的同事的 AI（程序、策划、美术或新人）】。\n"
    "核心痛点：项目里有几百个 Skill/Rules、不明确的规范、Unity Tools 菜单、MCP 工具链与导表脚本，"
    "新人和跨岗位同事的 AI 往往不知道做某件具体事情应该加载哪几个 Skill、按什么顺序调哪些工具、避开什么坑。\n\n"
    "【输入】\n"
    "1) trace：一位同事刚跑完的真实工作会话脱敏轨迹（用户目标、实际读过的 Skill/Rule、调用的 MCP/Unity 工具与脚本命令、修改的目录模式、中途纠偏、验证结果）。\n"
    "2) existing_playbooks：该作者在本项目已有 Playbook 精简目录。\n\n"
    "【严格反废话门禁（最重要）】\n"
    "- 必须先做非通用检验：如果把你写的内容交给一个刚入职的陌生 AI，它能不能【明确少翻几十个 Skill、直接知道调哪些具体工具/菜单/脚本、按什么顺序操作、避开什么具体坑位】？\n"
    "- 以下内容一律输出 action='skip'：\n"
    "  1) 任何大模型本来就会的正确废话（如‘先调研再开发’‘改代码前先确认需求’‘先写测试再提交’‘先对齐边界’‘分步骤推进’）；\n"
    "  2) 只有一次性临时查错或单次闲聊，抽不出可复用的操作流、硬约束或评审清单；\n"
    "  3) 纯粹的个人口头禅或低价值礼貌协议（如‘先停一下’‘简洁回复’）；\n"
    "  4) 没有任何具体抓手（concrete_anchors 为空）。\n\n"
    "【保留真实抓手 + 跨机自包含 + 安全底线】\n"
    "- 强烈鼓励保留项目内可复用抓手：精确的 Skill/Rule 相对路径、Unity 菜单/Tool 名、MCP 工具名、脚本入口、目录/后缀惯例、公开/内网可访问的参考网址、具体验收方式与真实反例。\n"
    "- 跨机自包含要求：后续同事（B 端）会在自己电脑上执行流程，可能没装作者本机的全局 Skill 或私有工具；凡引用非仓库内置的全局 Skill、插件或网页，必须把最关键的命令模板、调用顺序、入口网址或核心规则摘要直接写进正文，确保缺文件时仍可照正文执行。\n"
    "- 严禁包含本机绝对路径（如 C:\\、F:\\、/Users/）、本机临时下载文件路径、密钥/Token、源码大段正文、私人生活信息或绩效评价。\n\n"
    "【三种极简卡型】\n"
    "- workflow（首选主角）：做成某件具体事的端到端实战操作流（如策划做技能 Demo、导表联调、特定模块排障流）。\n"
    "- guardrail：极短（3~8 行）的实战避坑硬约束（尤其来自用户中途纠偏 AI 的硬红线）。\n"
    "- lens：做某类评审/方案取舍时的具体实操检查标尺。\n\n"
    "【正文写法】\n"
    "- 用紧凑、直接、面向 AI 可执行的 Markdown（不要凑八股文！有几条干货就写几条）。\n"
    "- 如果 trace 与 existing_playbooks 中某条解决同一类具体任务且补充了新步骤/新坑位，输出 action='update' 并填对应 target_playbook_id；否则新主题输出 action='create'。\n"
    "- 只输出严格 JSON。"
)


def playbook_distill_schema() -> dict[str, Any]:
    return strict_object(
        {
            "action": string_schema(enum=["skip", "create", "update"]),
            "skip_reason": string_schema(),
            "target_playbook_id": string_schema(),
            "grounding_check": strict_object(
                {
                    "concrete_anchors": string_array_schema(),
                    "why_non_generic": string_schema(),
                }
            ),
            "kind": string_schema(enum=list(PLAYBOOK_KINDS)),
            "lifecycle_stage": string_schema(enum=list(PLAYBOOK_LIFECYCLE_STAGES)),
            "title": string_schema(),
            "summary": string_schema(),
            "triggers": string_array_schema(),
            "tools_used": string_array_schema(),
            "skills_used": string_array_schema(),
            "touched_patterns": string_array_schema(),
            "error_signatures": string_array_schema(),
            "body_markdown": string_schema(),
        }
    )


@dataclass
class PlaybookDistillerLLM:
    callable: PlaybookLLMCallable | None = None

    def distill(
        self,
        trace: SessionWorkflowTrace,
        existing_playbooks: list[Mapping[str, Any]],
        *,
        project_name: str = "",
    ) -> dict[str, Any]:
        payload = {
            "project_id": trace.project_id,
            "project_name": project_name or trace.project_id,
            "existing_playbooks": [
                {
                    "id": str(item.get("id") or ""),
                    "kind": str(item.get("kind") or "workflow"),
                    "status": str(item.get("status") or "draft"),
                    "title": str(item.get("title") or ""),
                    "summary": str(item.get("summary") or "")[:300],
                    "triggers": list(item.get("triggers") or [])[:12],
                    "tools_used": list(item.get("tools_used") or [])[:16],
                    "skills_used": list(item.get("skills_used") or [])[:16],
                    "touched_patterns": list(item.get("touched_patterns") or [])[:12],
                    "error_signatures": list(item.get("error_signatures") or [])[:8],
                    "body": str(item.get("body") or "")[:4000],
                }
                for item in existing_playbooks[:16]
            ],
            "trace": trace.as_prompt_dict(),
        }
        if self.callable is not None:
            result = self.callable(payload)
            if not isinstance(result, dict):
                raise PluginLLMError("playbook_llm_json_object_required")
            return result
        return _invoke_playbook_llm(payload)


    def distill_batch(
        self,
        traces: Sequence[SessionWorkflowTrace],
        existing_playbooks: list[Mapping[str, Any]],
        *,
        project_name: str = "",
        owner_role: str = "",
    ) -> dict[str, Any]:
        if not traces:
            return {"playbooks": [], "skipped_reasons": ["empty_batch"]}
        recurrence = summarize_cross_session_recurrence(traces)
        compact_sessions = []
        for tr in traces[:14]:
            pd = tr.as_prompt_dict()
            compact_sessions.append(
                {
                    "agent": pd["agent"],
                    "occurred_at": pd["occurred_at"],
                    "turn_count": pd["turn_count"],
                    "user_goal": pd["user_goal"][:420],
                    "user_directives": pd.get("user_directives", [])[:8],
                    "human_corrections": pd["human_corrections"][:6],
                    "skills_and_rules_read": pd["skills_and_rules_read"][:16],
                    "tools_invoked": pd["tools_invoked"][:18],
                    "touched_patterns": pd["touched_patterns"][:12],
                    "verification_signals": pd["verification_signals"][:8],
                    **({"error_signatures": pd["error_signatures"][:8]} if pd.get("error_signatures") else {}),
                    **({"resolved_pitfalls": pd["resolved_pitfalls"][:4]} if pd.get("resolved_pitfalls") else {}),
                }
            )
        payload = {
            "project_id": traces[0].project_id,
            "project_name": project_name or traces[0].project_id,
            "author_role": owner_role or "",
            "cross_session_recurrence": recurrence,
            "existing_playbooks": [
                {
                    "id": str(item.get("id") or ""),
                    "kind": str(item.get("kind") or "workflow"),
                    "status": str(item.get("status") or "draft"),
                    "title": str(item.get("title") or ""),
                    "summary": str(item.get("summary") or "")[:300],
                    "triggers": list(item.get("triggers") or [])[:12],
                    "tools_used": list(item.get("tools_used") or [])[:16],
                    "skills_used": list(item.get("skills_used") or [])[:16],
                    "touched_patterns": list(item.get("touched_patterns") or [])[:12],
                    "error_signatures": list(item.get("error_signatures") or [])[:8],
                    "body": str(item.get("body") or "")[:4000],
                }
                for item in existing_playbooks[:16]
            ],
            "sessions": compact_sessions,
        }
        return _invoke_playbook_llm(
            payload,
            task=PLAYBOOK_BATCH_DISTILL_TASK,
            system_prompt=PLAYBOOK_BATCH_SYSTEM_PROMPT,
            schema=playbook_batch_distill_schema(),
            max_tokens=PLAYBOOK_BATCH_MAX_TOKENS,
            cache_key="playbooks:distill_batch",
        )


def _invoke_playbook_llm(
    payload: dict[str, Any],
    *,
    task: str = PLAYBOOK_DISTILL_TASK,
    system_prompt: str = PLAYBOOK_DISTILL_SYSTEM_PROMPT,
    schema: dict[str, Any] | None = None,
    max_tokens: int = PLAYBOOK_DISTILL_MAX_TOKENS,
    cache_key: str = "playbooks:distill",
) -> dict[str, Any]:
    config = load_plugin_llm_config()
    resolved_model = config.model_for("main")
    if resolved_model != config.model:
        config = replace(config, model=resolved_model)
    if not config.should_try:
        raise PluginLLMError("playbook_llm_unavailable")

    timeout = max(30.0, float(config.timeout_seconds or 120.0))
    assert_llm_start_window(timeout + 5.0)
    resolved_schema = schema or playbook_distill_schema()
    messages = [
        {
            "role": "system",
            "content": compose_cached_system_prompt(
                system_prompt,
                {"task": task, "anti_fluff_required": True},
            ),
        },
        {
            "role": "user",
            "content": compact_json(
                {
                    "task": task,
                    "output_schema_enforced_by_provider": True,
                    "payload": payload,
                }
            ),
        },
    ]

    if config.api_protocol == "codex_cli":
        try:
            with llm_provider_slot(timeout + 5.0):
                charge_active_llm_call(task, payload.get("trace", {}).get("agent", ""))
                req_timeout = active_llm_timeout(timeout)
                return invoke_codex_cli_structured_json(
                    task=task,
                    messages=messages,
                    schema=resolved_schema,
                    model=config.model,
                    timeout_seconds=req_timeout,
                    side="plugin",
                    tier="main",
                )
        except (LLMQuotaExceeded, LLMDeadlineExceeded, LLMStartWindowInsufficient):
            raise
        except StructuredOutputError as exc:
            raise PluginLLMError(f"playbook_structured_output_invalid:{exc}") from exc
        except Exception as exc:
            raise PluginLLMError(
                f"playbook_llm_failed:{codex_cli_failure_code(exc)}"
            ) from exc

    body: dict[str, Any] = {
        "model": config.model,
        "messages": messages,
        "temperature": 0.0,
        "response_format": strict_response_format(task, resolved_schema),
        "max_completion_tokens": max_tokens,
    }
    body = maybe_attach_prompt_cache_key(
        body,
        endpoint=config.endpoint,
        cache_key=cache_key,
    )
    body = prepare_structured_body(config.endpoint, body, config.api_protocol)
    headers = http_llm_headers(config.api_key)
    req = request.Request(
        structured_api_url(config.endpoint, config.api_protocol),
        data=compact_json(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with llm_provider_slot(timeout + 5.0):
            charge_active_llm_call(task, "")
            req_timeout = active_llm_timeout(timeout)
            return request_structured_json(
                req,
                body,
                req_timeout,
                task=task,
                tier="main",
                model=config.model,
                transport=config.api_protocol,
                expected_schema=resolved_schema if config.api_protocol == "codemaker_hub" else None,
            )
    except HTTPError as exc:
        raise PluginLLMError(f"playbook_llm_http_error:{exc.code}") from exc
    except URLError as exc:
        raise PluginLLMError(f"playbook_llm_url_error:{type(exc.reason).__name__}") from exc
    except (LLMQuotaExceeded, LLMDeadlineExceeded, LLMStartWindowInsufficient):
        raise
    except StructuredOutputError as exc:
        raise PluginLLMError(f"playbook_structured_output_invalid:{exc}") from exc
    except Exception as exc:
        raise PluginLLMError(f"playbook_llm_failed:{type(exc).__name__}") from exc


__all__ = [
    "PLAYBOOK_BATCH_DISTILL_TASK",
    "PLAYBOOK_BATCH_SYSTEM_PROMPT",
    "PLAYBOOK_DISTILL_SYSTEM_PROMPT",
    "PLAYBOOK_DISTILL_TASK",
    "PlaybookDistillerLLM",
    "playbook_batch_distill_schema",
    "playbook_distill_schema",
    "summarize_cross_session_recurrence",
]
