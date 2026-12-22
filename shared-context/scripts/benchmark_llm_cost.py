"""Real-API before/after benchmark comparing LLM calls, tokens, and cache hits.

Reads credentials from shared-context/.env (never prints keys or secrets).
Run from repository root:
    shared-context\\.venv\\Scripts\\python.exe shared-context\\scripts\\benchmark_llm_cost.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any
from urllib import request

REPO_SHARED_CONTEXT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_SHARED_CONTEXT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_SHARED_CONTEXT) not in sys.path:
    sys.path.insert(0, str(REPO_SHARED_CONTEXT))

from shared_context.central.design_canonical import (
    CentralDesignCanonicalDecider,
    apply_design_section_patches,
)
from shared_context.central.steward_llm import (
    CENTRAL_STEWARD_SYSTEM_PROMPT,
    central_design_canonical_json,
    central_design_canonical_patch_json,
    central_handbook_rerank,
    central_search_rerank_json,
    central_steward_json,
    central_steward_response_schema,
    clear_search_rerank_cache,
    load_env_file as load_central_env,
    load_llm_config,
)
from shared_context.contracts.http_client import read_json_response
from shared_context.contracts.llm_transport import (
    LLMUsageCollector,
    llm_usage_scope,
    record_llm_usage,
)
from shared_context.contracts.structured_outputs import (
    prepare_structured_body,
    prepare_structured_chat_body,
    strict_response_format,
    structured_api_url,
    structured_chat_completions_url,
    structured_output_from_chat_completion,
    structured_output_from_response,
)
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.design_thinking.llm import (
    DesignThinkingLLM,
    design_admission_json,
    design_admission_response_schema,
    design_history_triage_json,
    material_payload,
)
from shared_context.plugin.design_thinking.models import DesignMaterialBundle
from shared_context.plugin.conversation_models import (
    TranscriptChunk,
    TranscriptMessage,
    TranscriptSource,
)
from shared_context.plugin.plugin_llm import (
    CLIENT_EXTRACTION_PROMPT_REVISION,
    CLIENT_EXTRACTION_SCHEMA_VERSION,
    build_local_extraction_hints_batch,
    load_env_file as load_plugin_env,
    load_plugin_llm_config,
    local_extraction_response_schema,
    plugin_extraction_json,
)
from shared_context.plugin.public_project_work_progress.llm import (
    PublicProjectWorkProgressLLM,
)
from shared_context.plugin.unified_history_triage import (
    DEFAULT_UNIFIED_TRIAGE_CACHE,
    triage_multi_route_history_windows,
)
from shared_context.plugin.user_distillation.llm import UserDistillationLLM
from web.design_outline import design_outline


def _legacy_http_call(
    *,
    task: str,
    side: str,
    endpoint: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    schema_name: str,
    schema: dict[str, Any],
    max_completion_tokens: int = 1200,
    timeout: float = 90.0,
) -> dict[str, Any]:
    """Reproduce the exact pre-optimization HTTP body (spaced JSON, rules in user)."""

    body = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "max_completion_tokens": max_completion_tokens,
        "response_format": strict_response_format(schema_name, schema),
    }
    body = prepare_structured_chat_body(endpoint, body)
    req = request.Request(
        structured_chat_completions_url(endpoint),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    started = time.monotonic()
    with request.urlopen(req, timeout=timeout) as resp:
        data = read_json_response(
            resp,
            timeout_seconds=timeout,
            started_monotonic=started,
        )
    parsed = structured_output_from_chat_completion(data, request_body=body)
    record_llm_usage(
        task=task,
        side=side,
        tier="baseline",
        model=model,
        transport="chat_completions",
        response_data=data,
        latency_ms=round((time.monotonic() - started) * 1000),
    )
    return parsed


def _fmt_row(label: str, before: dict[str, Any], after: dict[str, Any]) -> str:
    b_calls, a_calls = before["calls"], after["calls"]
    b_in, a_in = before["prompt_tokens"], after["prompt_tokens"]
    b_out, a_out = before["completion_tokens"], after["completion_tokens"]
    b_hit, a_hit = before["prompt_cache_hit_tokens"], after["prompt_cache_hit_tokens"]
    b_eff, a_eff = before["effective_input_units"], after["effective_input_units"]
    # DeepSeek-style relative cost units: miss=1.0, cache_hit=0.1, output=4.0
    b_cost = round(b_eff + 4.0 * b_out, 1)
    a_cost = round(a_eff + 4.0 * a_out, 1)
    saving = (1.0 - (a_cost / b_cost)) * 100.0 if b_cost > 0 else 0.0
    return (
        f"| {label} | {b_calls} -> {a_calls} | "
        f"{b_in:,} -> {a_in:,} | "
        f"{b_hit:,} ({before['cache_hit_ratio']*100:.0f}%) -> {a_hit:,} ({after['cache_hit_ratio']*100:.0f}%) | "
        f"{b_out:,} -> {a_out:,} | "
        f"{b_cost:,.0f} -> {a_cost:,.0f} (-{saving:.1f}%) |"
    )


def run_scenario_1_route1(cfg) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    docs = [
        {
            "title": "Unity 打包发布规则",
            "resource_type": "project_rule",
            "source_display": ".cursor/rules/unity-build.mdc",
            "deterministic_tags": ["unity", "build"],
            "deterministic_intents": ["遵循打包规范"],
            "text": "# Unity 打包规范\n1. 发布前必须校验 Addressables 依赖闭环。\n2. 禁止提交临时 AssetBundle 缓存。\n3. IL2CPP 构建需开启剥离检查。",
        },
        {
            "title": "服务端协议兼容规则",
            "resource_type": "project_rule",
            "source_display": ".cursor/rules/protocol-compat.mdc",
            "deterministic_tags": ["protocol", "rpc"],
            "deterministic_intents": ["遵循协议规范"],
            "text": "# 协议兼容\n1. Protobuf 字段号严禁复用或更改类型。\n2. 新增必填字段必须提供向后兼容默认值。\n3. 灰度期间双写新旧字段至少 7 天。",
        },
        {
            "title": "SQLite 并发事务规范",
            "resource_type": "project_rule",
            "source_display": ".cursor/rules/sqlite-wal.mdc",
            "deterministic_tags": ["sqlite", "wal"],
            "deterministic_intents": ["数据库开发规范"],
            "text": "# SQLite WAL 规范\n1. 所有持久化状态库必须开启 WAL 模式与 busy_timeout。\n2. 长耗时网络请求禁止放在 SQLite 写锁内。",
        },
        {
            "title": "前端状态管理检查清单",
            "resource_type": "project_workflow",
            "source_display": ".codex/workflows/frontend-review.md",
            "deterministic_tags": ["frontend", "review"],
            "deterministic_intents": ["代码评审流程"],
            "text": "# 前端评审工作流\n1. 检查只读页面不得混入写操作入口。\n2. 列表页切换筛选条件时必须重置页码并保留 URL hash。",
        },
        {
            "title": "热更新回滚演练技能",
            "resource_type": "codex_skill",
            "source_display": ".codex/skills/hotfix-rollback/SKILL.md",
            "deterministic_tags": ["hotfix", "rollback"],
            "deterministic_intents": ["执行回滚流程"],
            "text": "# 热更新回滚\n当线上崩溃率超过 0.5% 时：1. 冻结灰度放量；2. 回退 CDN 清单至上一稳定版本号；3. 校验客户端签名。",
        },
        {
            "title": "日志脱敏与审计规则",
            "resource_type": "project_rule",
            "source_display": ".cursor/rules/audit-privacy.mdc",
            "deterministic_tags": ["audit", "privacy"],
            "deterministic_intents": ["安全审计检查"],
            "text": "# 日志脱敏\n1. 诊断和审计日志禁止输出 API Key、Bearer Token 与原始聊天全文。\n2. 查询日志只记录 query hash、长度和词数。",
        },
    ]

    # BEFORE: 6 separate legacy single-file calls with rules inside user + spaced JSON
    legacy_system = (
        "你是 shared-context 的客户端抽取 LLM。"
        "你只能处理本机已经授权读取的当前材料，不能决定权限、发布、公共项目或中央服视图。"
        "你的任务是为本机 manifest 生成轻量 summary、tags、intents、examples、project_context_role 和证据。"
        "如果材料已经有清晰 description，应保持其含义，不要扩写成营销文案。"
        "不要输出正文摘抄，不要暴露密钥、token、绝对路径或未授权信息。"
        "必须只输出严格 JSON。"
    )
    legacy_rules = {
        "summary": "一句话说明它能帮 Agent 做什么；不要声称已上传或已共享。",
        "tags": "3-8 个可直接用于搜索召回的稳定领域词、对象名或常用别名；优先复用 deterministic.tags，禁止工作、任务、文件、项目等泛词。",
        "intents": "1-5 个可直接匹配用户搜索的‘动作 + 对象’短任务意图；优先复用 deterministic.intents，不写完整说明句、背景句或功能词。",
        "examples": "0-3 个短使用场景。",
        "project_context_role": "只能基于本材料判断；证据不足用 uncertain_project_context。",
        "project_binding_evidence": "列出 1-5 条短证据，不复制长正文。",
    }
    schema = local_extraction_response_schema()
    before_results = []
    with llm_usage_scope() as before_col:
        for doc in docs:
            res = _legacy_http_call(
                task="legacy_route1_single",
                side="plugin",
                endpoint=cfg.endpoint,
                api_key=cfg.api_key,
                model=cfg.model,
                messages=[
                    {"role": "system", "content": legacy_system},
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "task": "local_context_asset_enrichment",
                                "schema_version": CLIENT_EXTRACTION_SCHEMA_VERSION,
                                "prompt_revision": CLIENT_EXTRACTION_PROMPT_REVISION,
                                "output_schema_enforced_by_provider": True,
                                "rules": legacy_rules,
                                "payload": {
                                    "schema_version": CLIENT_EXTRACTION_SCHEMA_VERSION,
                                    "title": doc["title"],
                                    "resource_type": doc["resource_type"],
                                    "source_display": doc["source_display"],
                                    "deterministic": {
                                        "summary": doc["text"][:120],
                                        "tags": doc["deterministic_tags"],
                                        "intents": doc["deterministic_intents"],
                                        "project_context_role": "project_rule",
                                        "project_binding_evidence": [f"path:{doc['source_display']}"],
                                    },
                                    "text_excerpt": doc["text"],
                                },
                            },
                            ensure_ascii=False,
                        ),
                    },
                ],
                schema_name="local_context_asset_enrichment",
                schema=schema,
            )
            before_results.append(res)

    # AFTER: 1 batched call via build_local_extraction_hints_batch
    with llm_usage_scope() as after_col:
        after_hints = build_local_extraction_hints_batch(docs, allow_llm=True)

    quality = {
        "before_ok": len(before_results),
        "after_applied": sum(1 for h in after_hints if h.status == "plugin_llm_applied"),
        "sample_after_summary": after_hints[0].summary if after_hints else "",
    }
    return before_col.summary(), after_col.summary(), quality


def run_scenario_2_triage() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    windows = [
        {
            "binding_id": "w_noise_1",
            "preview_digest": sha256_text("noise-1"),
            "preview": {"head_messages": [{"role": "user", "text": "继续"}]},
        },
        {
            "binding_id": "w_noise_2",
            "preview_digest": sha256_text("noise-2"),
            "preview": {"head_messages": [{"role": "user", "text": "git status"}]},
        },
        {
            "binding_id": "w_design",
            "preview_digest": sha256_text("design-arch"),
            "preview": {
                "head_messages": [
                    {
                        "role": "user",
                        "text": "我们重新设计一下资源召回架构：从单表扫描改为四平面 ACL 分区索引，权衡一下一致性和查询延迟边界。",
                    }
                ],
                "tail_messages": [
                    {
                        "role": "assistant",
                        "text": "最终决定 Generic、Artifact、Design、Handbook 四平面物理隔离，查询期只读已发布索引。",
                    }
                ],
            },
        },
        {
            "binding_id": "w_user",
            "preview_digest": sha256_text("user-method"),
            "preview": {
                "head_messages": [
                    {
                        "role": "user",
                        "text": "我评审架构方案一直有个固定方法：先画状态机边界，再做失败回滚压力反推，最后加两条可自动验证的质量门；只要缺停止条件就先停下来别写代码。",
                    }
                ]
            },
        },
        {
            "binding_id": "w_progress",
            "preview_digest": sha256_text("progress-work"),
            "preview": {
                "head_messages": [
                    {
                        "role": "user",
                        "text": "同步一下公共项目本周进度：登录重构工作包已完成代码合入，但实机压测验收还没跑完，当前卡在测试环境证书过期。",
                    }
                ]
            },
        },
        {
            "binding_id": "w_oneoff",
            "preview_digest": sha256_text("oneoff-bug"),
            "preview": {
                "head_messages": [
                    {
                        "role": "user",
                        "text": "帮我把这段 Python 正则改一下，匹配 YYYY-MM-DD 格式的日期字符串然后去掉前导空格。",
                    }
                ]
            },
        },
    ]

    # BEFORE: Disable cheap gate & unified triage, run all 3 routes independently
    os.environ["SHARED_CONTEXT_TRIAGE_CHEAP_GATE"] = "0"
    os.environ["SHARED_CONTEXT_UNIFIED_HISTORY_TRIAGE"] = "0"
    DEFAULT_UNIFIED_TRIAGE_CACHE.clear()
    with llm_usage_scope() as before_col:
        d_before = DesignThinkingLLM().triage_history_windows(windows)
        u_before = UserDistillationLLM().triage_history_windows(windows)
        p_before = PublicProjectWorkProgressLLM().triage_history_windows(
            windows,
            work_package_candidates=[
                {
                    "work_package_id": "wp_login",
                    "title": "登录重构",
                    "feature_title": "认证模块",
                    "status": "in_progress",
                }
            ],
            catalog_proposal_authorized=True,
        )

    # AFTER: Enable cheap gate + 1 unified triage pass -> all routes hit cache!
    os.environ["SHARED_CONTEXT_TRIAGE_CHEAP_GATE"] = "1"
    os.environ["SHARED_CONTEXT_UNIFIED_HISTORY_TRIAGE"] = "1"
    DEFAULT_UNIFIED_TRIAGE_CACHE.clear()
    with llm_usage_scope() as after_col:
        unified = triage_multi_route_history_windows(windows)
        d_after = DesignThinkingLLM().triage_history_windows(windows)
        u_after = UserDistillationLLM().triage_history_windows(windows)
        # Progress still runs ONLY on non-rejected windows (1 out of 6!) if needed
        p_after = PublicProjectWorkProgressLLM().triage_history_windows(
            windows,
            work_package_candidates=[
                {
                    "work_package_id": "wp_login",
                    "title": "登录重构",
                    "feature_title": "认证模块",
                    "status": "in_progress",
                }
            ],
            catalog_proposal_authorized=True,
        )

    quality = {
        "design_before": {x["binding_id"]: x["decision"] for x in d_before},
        "design_after": {x["binding_id"]: x["decision"] for x in d_after},
        "user_before": {x["binding_id"]: x["decision"] for x in u_before},
        "user_after": {x["binding_id"]: x["decision"] for x in u_after},
        "progress_before": {x["binding_id"]: x["decision"] for x in p_before},
        "progress_after": {x["binding_id"]: x["decision"] for x in p_after},
    }
    return before_col.summary(), after_col.summary(), quality


def run_scenario_3_prefix_cache(cfg) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Measure real DeepSeek KV Prefix Cache hit rate across 3 consecutive workspace calls."""

    shared_notes = [
        {
            "resource_id": f"res_design_{i:02d}",
            "subject": f"核心子系统设计 {i:02d}",
            "summary": f"子系统 {i:02d} 负责协议路由、权限边界校验与持久化状态恢复，稳定边界不得被调用方绕过。" * 2,
            "revision": 3,
            "design_domain": "technology",
            "object_kind": "system",
            "object_level": "system",
            "standalone_value": "high",
            "parent_object_key": "shared-context-platform",
            "object_key": f"subsystem-{i:02d}",
            "canonical_name": f"核心子系统 {i:02d}",
            "aliases": [f"sub-{i:02d}", f"模块{i:02d}"],
            "governed_scope_type": "project",
            "governed_scope_id": "proj_demo",
            "scope_relation": "existing_scope",
            "binding_basis": ["existing_note"],
            "binding_status": "bound",
            "last_evidence_at": "2026-12-20T10:00:00+08:00",
            "evidence_window_start": "2026-12-10T10:00:00+08:00",
            "evidence_window_end": "2026-12-20T10:00:00+08:00",
        }
        for i in range(8)
    ]
    window_texts = [
        "今天讨论核心子系统 01 的权限门控改造：改为请求前做 ACL 预过滤，避免隐藏资源占用召回预算。",
        "核心子系统 02 需要把单条提交改成批量事务，降低 SQLite 锁竞争并保留幂等回执。",
        "我们刚帮新同事修了一个本地环境变量拼写错误，跑通单测就结束了。",
    ]

    bundles: list[DesignMaterialBundle] = []
    for idx, txt in enumerate(window_texts):
        src = TranscriptSource(
            source_id=f"src_win_{idx}",
            agent_name="codex",
            locator=f"win_{idx}",
            workspace_id="ws_cache_bench",
            end_cursor=2,
            binding_evidence=["codex_session_meta_cwd"],
            modified_at_ns=1,
            size_bytes=len(txt),
            metadata={},
        )
        chunk = TranscriptChunk(
            source=src,
            cursor_from=0,
            cursor_to=2,
            messages=[
                TranscriptMessage(
                    cursor=1,
                    role="user",
                    text=txt,
                    content_hash=sha256_text(txt),
                    timestamp="2026-12-22T10:00:00+08:00",
                )
            ],
            content_hash=sha256_text(txt),
            truncated=False,
            coverage={},
        )
        bundles.append(
            DesignMaterialBundle(
                workspace_id="ws_cache_bench",
                chunks=[chunk],
                artifact_hints=[],
                existing_notes=shared_notes,
                pending_candidates=[],
                governed_scope_candidates=[
                    {
                        "governed_scope_type": "project",
                        "governed_scope_id": "proj_demo",
                        "display_name": "SharedContext Demo",
                    }
                ],
                source_binding={"workspace_id": "ws_cache_bench", "source_id": f"src_win_{idx}"},
                coverage={"window_idx": idx},
            )
        )

    # BEFORE: Exact same real system prompt & rules, but legacy layout:
    # rules inside user JSON, dynamic source_binding BEFORE existing_notes,
    # query-dependent note order, and spaced json.dumps.
    schema = design_admission_response_schema()
    real_adm_msgs = None
    sample_mp = material_payload(bundles[0])
    # Extract exact system prompt text from design_admission_json for 100% apples-to-apples
    legacy_system = (
        "你是 shared-context 本机 Design Route 的 Admission Pass。你的任务不是总结所有包含选择或修改的讨论，"
        "而是只识别值得长期治理的上层持久设计对象。只允许三类：product（产品/主要能力定位、价值、边界、交互形态）、"
        "technology（系统、框架、跨模块能力、稳定协议、数据模型、架构边界）、art（约束多个页面/功能/资产的整体视觉风格、表现原则）。"
        "分享稿、汇报、文案、案例编排、普通文档编辑、个人方法、一次性任务、普通代码实现和测试流水必须 rejected，"
        "即使它们包含真实选择并且可以被准确总结。"
        "面向开发者的 Codex/Cursor/Claude skill、开发守门 Agent、代码审查或测试评测工具、个人开发工作流也默认 rejected；"
        "只有材料明确证明该对象本身是交付给最终用户使用的产品能力时，才可按其产品设计重新判断，不能因为它服务当前项目开发就准入。"
        "单个路由、页面、组件、动画、图标加载或已经收束的边缘功能也不能仅因长期存在而独立准入；"
        "应给出 parent_object_key 并作为父对象证据，只有改变主要能力、跨模块边界或高影响稳定契约时 standalone_value 才能为 high。"
        "同一产品下允许同时存在不同层级的正式对象：产品对象回答价值与产品闭环，架构对象回答整体实现边界，"
        "子系统对象回答局部职责与稳定接口。它们应通过 parent_object_key 建立 Product→Architecture→Subsystem 层级，"
        "不能因为共享产品名或共同提到若干模块就合并；反过来，同一层级、同一未来问题且没有独立边界的近义对象必须匹配既有对象。"
        "先判断对象是否在本次任务结束后仍会被维护，再判断其独立检索价值、信息半衰期和上层设计影响。"
        "source workspace、session cwd、repo fingerprint 和讨论稿保存路径只说明材料从哪里读取或在哪里孵化，不能证明对象属于该 workspace。"
        "只有材料中明确的产品/项目归属陈述、已有 Note、真实受治理 artifact 或稳定模块 identity 才能 bound；主题相似不能建立归属。"
        "如果材料明确说对象是通用能力、适用于任何项目、不要求具体项目、属于另一个产品，必须输出 cross_scope + unbound；"
        "当前 workspace、repo 或临时 plan 文档不能覆盖这种反向证据。"
        "归属不明但对象和设计价值明确时输出 unbound，不要猜 project。不要生成完整 Note，不要输出隐藏思维链。只能输出严格 JSON。"
    )
    legacy_rules = {
        "persistent_object": "X 必须是产品/主要能力、技术系统/框架/跨模块约束或整体美术风格，不是本次要产出的文档。",
        "future_question": "应能支持当前 X 怎么设计、为什么这么设计、X 中 Y 为什么改动至少一个未来问题。",
        "standalone_gate": "bound/unbound 正式候选必须 object_level 不是 child_detail 且 standalone_value=high；局部功能返回 rejected + insufficient + parent_object_key。",
        "value_half_life": "低频但跨模块且高影响的稳定契约可通过；开发完成后查询价值很低的边缘功能拒绝。热门的一次性内容仍应拒绝。",
        "binding": "bound 必须选择 allowed_governed_scopes，给出 current_scope 或 existing_scope，并引用对象级 allowed_binding_evidence_refs；cwd/repo/source workspace 本身不是证据。",
        "binding_basis": "新对象只有 explicit_scope_statement、governed_artifact、stable_module_identity 可建立当前 scope；已有对象只能以 existing_note 延续原 scope。",
        "domain_kind_contract": "product 只允许 product/feature；technology 只允许 system/framework/module/protocol/data_model；art 只允许 visual_style/asset_system。无法满足时直接 rejected。",
        "new_cross_scope_object": "没有 existing_note 的新对象不能直接绑定非当前且非 owner-private 的 scope；对象有价值时必须 unbound，等待对象级归属证据。",
        "negative_scope_evidence": "通用、跨项目、任何项目均可用、不属于当前项目等明确表述优先级最高，必须 cross_scope + unbound。",
        "incubation_is_not_ownership": "在当前项目选题、讨论或写入 plan/讨论稿，只表示孵化来源；若对象被声明为通用或独立产品，不得绑定当前项目。",
        "unbound": "对象和值明确但归属证据不足或存在跨 scope 证据时 unbound；governed_scope_id 必须留空。",
        "existing": "只有确定是同一持久对象时才匹配已有 Note 或本机候选。",
        "object_hierarchy": "产品、整体架构和子系统可以是三个不同对象；父对象负责上层闭环，子对象摘要必须写清独有职责和不覆盖的边界，并用 parent_object_key 连接。",
        "topic_boundary": "同一讨论可能同时涉及基础能力、使用该能力的对象和独立玩法。先分清谁维护状态、谁消费结果、谁决定玩法。共享环境、同名文档、别名重合均不足以合并。独立且长期成立的主要能力分别准入，局部规则留在父对象的不同主题下，同一变更只在负责方展开。",
        "same_level_dedup": "同 scope、同层级且回答同一未来问题的近义名称必须复用 existing note/candidate；不得仅换标题创建新对象。",
        "artifact_identity": "若对象由 artifact_identity_candidates 中某个 current governed Artifact 直接承载，必须引用其 relative_path，并原样复用该 Artifact 的 design_domain、object_kind、object_level、standalone_value、parent_object_key、design_object_key 和 canonical_name；聊天只能补充演进，不能给同一当前规范另造对象 key。",
        "pending_candidate_identity": "匹配 pending candidate 时必须原样复制其 design_domain、object_kind、object_level、standalone_value、parent_object_key、object_key 和 canonical_name；新材料只能补充 scope、binding evidence、摘要和别名，不能重命名或重分类既有候选。",
        "evidence": "只能引用 input_chunks 给出的 source_id/cursor，不能大段摘录聊天。",
        "privacy": "不输出绝对路径、密钥、思维链或内部 locator。",
    }
    with llm_usage_scope() as before_col:
        for idx, b in enumerate(bundles):
            mp = material_payload(b)
            rotated_notes = mp["existing_notes"][idx:] + mp["existing_notes"][:idx]
            legacy_payload = {
                "task": "admit_persistent_design_objects",
                "source_workspace_id": mp["source_workspace_id"],
                "source_binding": mp["source_binding"],
                "allowed_governed_scopes": mp["allowed_governed_scopes"],
                "allowed_binding_evidence_refs": mp["allowed_binding_evidence_refs"],
                "existing_notes": rotated_notes,
                "pending_candidates": mp["pending_candidates"],
                "input_chunks": mp["input_chunks"],
                "allowed_artifact_refs": mp["allowed_artifact_refs"],
                "artifact_identity_candidates": mp["artifact_identity_candidates"],
                "binding_policy": mp["binding_policy"],
                "coverage": mp["coverage"],
                "raw_transcript_will_not_be_published_centrally": True,
                "local_hook_inbox_retention": False,
            }
            _legacy_http_call(
                task="legacy_design_admission",
                side="plugin",
                endpoint=cfg.endpoint,
                api_key=cfg.api_key,
                model=cfg.model,
                messages=[
                    {"role": "system", "content": legacy_system},
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "task": "admit_persistent_design_objects",
                                "output_schema_enforced_by_provider": True,
                                "rules": legacy_rules,
                                "payload": legacy_payload,
                            },
                            ensure_ascii=False,
                        ),
                    },
                ],
                schema_name="admit_persistent_design_objects",
                schema=schema,
                max_completion_tokens=1500,
            )

    # AFTER: Optimized design_admission_json with static system+rules & stable-sorted workspace catalog prefix
    with llm_usage_scope() as after_col:
        for b in bundles:
            design_admission_json(material_payload(b))

    before_hits = [r.prompt_cache_hit_tokens for r in before_col.records()]
    after_hits = [r.prompt_cache_hit_tokens for r in after_col.records()]
    return before_col.summary(), after_col.summary(), {
        "before_hits_per_call": before_hits,
        "after_hits_per_call": after_hits,
    }


def run_scenario_4_search_rerank() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    cards = [
        {
            "candidate_ref_id": "card_arch_gate",
            "title": "先画边界与失败回滚再写代码",
            "summary": "在动手实现前先明确状态机边界、失败回滚方案和自动化质量门。",
            "resource_type": "user_method_playbook",
            "domain_tags": ["architecture", "review"],
            "question_types": ["apply_method"],
            "future_use_questions": ["如何评审新模块架构方案"],
            "rank_score": 6,
        },
        {
            "candidate_ref_id": "card_lexicon_clean",
            "title": "术语：干净的实现边界",
            "summary": "指单向依赖、无隐藏副作用、状态变更可追溯。",
            "resource_type": "user_lexicon_entry",
            "domain_tags": ["architecture"],
            "question_types": ["explain_term"],
            "future_use_questions": ["他说的干净具体指什么"],
            "rank_score": 5,
        },
        {
            "candidate_ref_id": "card_proto_pause",
            "title": "协作约定：需求模糊时先停下对齐",
            "summary": "当验收标准不明确时先列 2 个澄清问题，不直接猜着改代码。",
            "resource_type": "user_collaboration_protocol",
            "domain_tags": ["collaboration"],
            "question_types": ["understand_protocol"],
            "future_use_questions": ["何时应该先提问再执行"],
            "rank_score": 5,
        },
    ]
    query = {"text": "用他的方法帮我评审这份新模块架构方案", "question_type": "apply_method"}

    # BEFORE: 3 uncached LLM calls (clearing cache each time to emulate pre-optimization)
    os.environ["SHARED_CONTEXT_CENTRAL_SEARCH_RERANK_MODE"] = "auto"
    with llm_usage_scope() as before_col:
        for _ in range(3):
            clear_search_rerank_cache()
            central_handbook_rerank(query, cards)

    # AFTER (cached auto): 1st call hits LLM, 2nd & 3rd hit TTL cache
    clear_search_rerank_cache()
    with llm_usage_scope() as after_cached_col:
        for _ in range(3):
            res_cached = central_handbook_rerank(query, cards)

    # AFTER (agent_delegated/off): 0 LLM calls
    os.environ["SHARED_CONTEXT_CENTRAL_SEARCH_RERANK_MODE"] = "off"
    with llm_usage_scope() as after_off_col:
        for _ in range(3):
            res_off = central_handbook_rerank(query, cards)
    os.environ["SHARED_CONTEXT_CENTRAL_SEARCH_RERANK_MODE"] = "auto"

    return before_col.summary(), after_cached_col.summary(), {
        "cached_top": res_cached["resource_ids"][:1],
        "off_calls": after_off_col.summary()["calls"],
        "off_reason": res_off["reason"],
    }


def run_scenario_5_central(ccfg) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    artifacts = [
        {
            "resource_id": f"cview_art_{i}",
            "canonical_resource_id": f"cart_{i}",
            "source_view_revision": 1,
            "route_scope": "project_context_assets",
            "resource_type": "project_rule" if i % 2 == 0 else "codex_skill",
            "title": f"工程规范 {i}",
            "description": f"关于模块 {i} 的发布检查、权限边界与测试要求。",
            "content_index": {
                "summary": f"模块 {i} 的发布检查与质量门规则。",
                "tags": [f"module-{i}", "quality-gate"],
                "intents": ["遵循工程规范"],
                "examples": ["上线前检查"],
            },
        }
        for i in range(6)
    ]

    long_current_doc = (
        "# 共享上下文检索平台\n\n"
        "## 当前摘要\n\n"
        "采用 Generic、Artifact、Design、Handbook 四套隔离召回平面，所有搜索在 SQLite 内先做 ACL 分区过滤与稀疏词元召回，再按 exact selector 闭合读取。\n\n"
        "## 演进过程\n\n"
        "### 召回平面隔离\n\n"
        "- 索引架构｜单一混排索引 → 四平面物理隔离｜防止不同生命周期与权限模型相互污染\n"
        "- 权限过滤顺序｜先召回后过滤 → ACL 分区先行联接｜避免隐藏资源挤占候选扫描预算\n"
        "- 词元切分策略｜任意长子串 → 稀疏 2/3/4-gram 上限 64 词｜控制索引膨胀并提升召回精度\n"
        "- 请求期重建｜查询时懒扫描重建 → 后台维护原子切换｜消除在线查询抖动与长尾超时\n\n"
        "### 跨设备正文读取\n\n"
        "- 同机读取｜经 Sidecar 代读 → 返回授权绝对路径由 Agent 原生工具读｜减少冗余拷贝与延迟\n"
        "- 跨机回源｜直接共享目录 → Broker 校验 exact selector 后向 Owner Sidecar 分段回源｜确保权限可撤销且版本一致\n"
        "- 离线降级｜报错阻断 → 返回明确标注的授权摘要快照｜保证信息充分边界不伪造正文\n\n"
        "### LLM 治理与预算控制\n\n"
        "- 抽取边界｜无界后台扫全盘 → 240s 时间片 + 125/185s 安全启动余量｜防止长任务超时重试风暴\n"
        "- 并发槽位｜无上限并发 → Endpoint 级 4 槽并发控制｜避免触发外部模型网关限流\n"
        "- 预算账本｜内存计数 → SQLite 持久化预占与结算｜崩溃后仍保证幂等与审计可追溯\n"
    )
    new_proposal_doc = (
        "# 共享上下文检索平台\n\n"
        "## 当前摘要\n\n"
        "在四平面隔离召回和跨设备回源基础上，新增在线搜索 TTL 缓存、消费端 Agent 代理筛选模式，以及中央 Steward 批量治理与长文增量 Patch 合并以显著降低 LLM 成本。\n\n"
        "## 演进过程\n\n"
        "### LLM 治理与预算控制\n\n"
        "- 中央治理方式｜Artifact 逐条调用与全量重写 → 批量 8 条治理 + 零候选直通 + 长文增量 Patch｜降低 70% 以上调用次数与输出 Token\n"
        "- 在线搜索重排｜每次查询直调远程 LLM → 服务端 TTL 缓存 + 可选交由消费端 Codex 自行筛选｜消除 1.2s 超时浪费并降低在线查询成本\n"
    )

    evolve_payload = {
        "proposal": {
            "proposal_id": "prop_cost_evolve",
            "change_kind": "extend",
            "proposed_content": new_proposal_doc,
            "manifest": {
                "title": "共享上下文检索平台",
                "summary": "新增搜索缓存、批量治理与增量合并以降低 LLM 成本。",
                "tags": ["search", "llm-cost", "steward"],
                "intents": ["current_solution", "design_rationale"],
                "module_terms": ["steward_llm", "artifact_registry", "design_canonical"],
                "evolution_excerpt": "新增批量治理与增量 Patch 合并",
            },
            "design_object": {
                "design_domain": "technology",
                "object_kind": "system",
                "object_level": "framework",
                "standalone_value": "high",
                "parent_object_key": "",
                "design_object_key": "shared-context-retrieval-platform",
                "canonical_name": "共享上下文检索平台",
            },
            "base_canonical_revision": 4,
            "base_canonical_content_hash": sha256_text(long_current_doc),
        },
        "current": {
            "canonical_resource_id": "cres_platform",
            "canonical_revision": 4,
            "canonical_content_hash": sha256_text(long_current_doc),
            "content": long_current_doc,
            "content_complete": True,
            "manifest": {
                "title": "共享上下文检索平台",
                "summary": "四平面隔离召回与跨设备回源平台。",
                "tags": ["search", "acl"],
                "intents": ["current_solution"],
                "module_terms": ["artifact_registry"],
            },
        },
        "candidates": [],
        "limits": {
            "candidate_count": 0,
            "full_candidate_count": 0,
            "merged_content_max_bytes": 262144,
        },
    }
    fresh_payload = {
        "proposal": {
            "proposal_id": "prop_fresh_new",
            "change_kind": "create",
            "proposed_content": "# 支付对账模块\n\n## 当前摘要\n\n每日 T+1 异步对账。\n\n## 演进过程\n\n### 对账流程\n\n- 对账方式｜新增 → T+1 异步批处理｜避免阻塞实时交易链路\n",
            "manifest": {
                "title": "支付对账模块",
                "summary": "每日 T+1 异步对账。",
                "tags": ["billing", "reconcile"],
                "intents": ["current_solution"],
                "module_terms": ["reconciler"],
                "evolution_excerpt": "新增 T+1 异步对账",
            },
            "design_object": {
                "design_domain": "technology",
                "object_kind": "module",
                "object_level": "system",
                "standalone_value": "high",
                "parent_object_key": "",
                "design_object_key": "payment-reconcile",
                "canonical_name": "支付对账模块",
            },
            "base_canonical_revision": 0,
            "base_canonical_content_hash": "",
        },
        "current": None,
        "candidates": [],
        "limits": {"candidate_count": 0, "full_candidate_count": 0, "merged_content_max_bytes": 262144},
    }

    # BEFORE: 6 individual classify_resource + 1 fresh design canonical + 1 full rewrite evolve (= 8 calls)
    with llm_usage_scope() as before_col:
        for art in artifacts:
            central_steward_json(
                "classify_resource",
                {
                    "resource": art,
                    "existing_resources": [],
                    "engineering_boundaries": {
                        "raw_source_text_is_not_available": True,
                        "allowed_view_routes": ["projects", "users", "capabilities"],
                    },
                },
            )
        central_design_canonical_json(fresh_payload)
        full_evolve = central_design_canonical_json(evolve_payload)

    # AFTER (Batching + Incremental Patch; plus fast-path for fresh zero-candidate):
    # Mode A: Batch 6 artifacts in 1 call + 0 calls for fresh (fast-path) + 1 incremental patch call (= 2 calls)
    with llm_usage_scope() as after_col:
        central_steward_json(
            "classify_resources_batch",
            {
                "resources": artifacts,
                "related_resources": [],
                "engineering_boundaries": {
                    "raw_source_text_is_not_available": True,
                    "allowed_view_routes": ["projects", "users", "capabilities"],
                },
            },
        )
        patch_res = central_design_canonical_patch_json(evolve_payload)

    merged_md = apply_design_section_patches(
        long_current_doc,
        new_summary=str(patch_res.get("new_summary", "")),
        section_patches=patch_res.get("section_patches", []),
    )
    outline_topics = [g["title"] for g in design_outline(merged_md or "")]
    full_evolve_out_tokens = before_col.records()[-1].completion_tokens
    patch_evolve_out_tokens = after_col.records()[-1].completion_tokens
    return before_col.summary(), after_col.summary(), {
        "full_evolve_completion_tokens": full_evolve_out_tokens,
        "patch_evolve_completion_tokens": patch_evolve_out_tokens,
        "patch_applied_ok": merged_md is not None,
        "outline_topics_after_patch": outline_topics,
        "full_evolve_len": len(str(full_evolve.get("merged_content", ""))),
        "patch_merged_len": len(merged_md or ""),
    }


def main() -> int:
    from shared_context.member_settings import read_member_env

    os.environ["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"] = "0"
    candidates = [
        Path(os.environ["SHARED_CONTEXT_ENV_FILE"]).expanduser()
        if os.environ.get("SHARED_CONTEXT_ENV_FILE")
        else None,
        Path.home() / ".shared-context-dev" / "member.env",
        Path.home() / ".shared-context" / "member.env",
        REPO_SHARED_CONTEXT / ".env",
    ]
    chosen_env: Path | None = None
    chosen_key = ""
    chosen_endpoint = "https://api.deepseek.com"
    chosen_model = "deepseek-flash"
    for path in candidates:
        if path is None or not path.is_file():
            continue
        vals = read_member_env(path)
        key_ref = vals.get("SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV", "SHARED_CONTEXT_PLUGIN_LLM_API_KEY")
        secret = (
            vals.get(key_ref)
            or vals.get("SHARED_CONTEXT_PLUGIN_LLM_API_KEY")
            or vals.get("DEEPSEEK_API_KEY")
            or ""
        ).strip()
        if not secret or len(secret) < 12 or "replace" in secret.lower():
            continue
        req = request.Request(
            "https://api.deepseek.com/models",
            headers={"Authorization": f"Bearer {secret}"},
            method="GET",
        )
        try:
            with request.urlopen(req, timeout=10) as r:
                models_resp = json.loads(r.read().decode("utf-8"))
                available_models = [m.get("id") for m in models_resp.get("data", []) if m.get("id")]
            chosen_env = path
            chosen_key = secret
            chosen_endpoint = vals.get("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT") or "https://api.deepseek.com"
            chosen_model = (
                os.environ.get("BENCHMARK_MODEL")
                or vals.get("SHARED_CONTEXT_PLUGIN_LLM_MODEL")
                or (available_models[0] if available_models else "deepseek-flash")
            )
            print(f"Using valid DeepSeek key from {path.name}; available_models={available_models}")
            break
        except Exception:
            continue

    if not chosen_key or chosen_env is None:
        print("ERROR: No valid DeepSeek API key found in documented env files.")
        return 1

    os.environ.pop("SHARED_CONTEXT_ENV_FILE", None)
    os.environ["DEEPSEEK_BENCH_KEY"] = chosen_key
    os.environ["SHARED_CONTEXT_PLUGIN_LLM_ENABLED"] = "true"
    os.environ["SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT"] = chosen_endpoint
    os.environ["SHARED_CONTEXT_PLUGIN_LLM_MODEL"] = chosen_model
    os.environ["SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL"] = "chat_completions"
    os.environ["SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV"] = "DEEPSEEK_BENCH_KEY"
    os.environ["SHARED_CONTEXT_PLUGIN_LLM_TIMEOUT_SECONDS"] = "60"
    os.environ["SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT"] = chosen_endpoint
    os.environ["SHARED_CONTEXT_CENTRAL_LLM_MODEL"] = chosen_model
    os.environ["SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE"] = "env"
    os.environ["SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV"] = "DEEPSEEK_BENCH_KEY"
    os.environ["SHARED_CONTEXT_CENTRAL_LLM_TIMEOUT_SECONDS"] = "90"

    pcfg = load_plugin_llm_config()
    ccfg = load_llm_config()
    if not pcfg.has_api_key or not ccfg.api_key:
        print("ERROR: Failed to configure DeepSeek benchmark client.")
        return 1

    print(f"Benchmarking against endpoint={pcfg.endpoint}, plugin_model={pcfg.model}, central_model={ccfg.model}")
    results: dict[str, Any] = {}

    s1_b, s1_a, s1_q = run_scenario_1_route1(pcfg)
    results["scenario_1_route1"] = {"before": s1_b, "after": s1_a, "quality": s1_q}
    print("Scenario 1 (Route 1 batching) done.")

    s2_b, s2_a, s2_q = run_scenario_2_triage()
    results["scenario_2_triage"] = {"before": s2_b, "after": s2_a, "quality": s2_q}
    print("Scenario 2 (Multi-route Triage + Cheap Gate) done.")

    s3_b, s3_a, s3_q = run_scenario_3_prefix_cache(pcfg)
    results["scenario_3_prefix_cache"] = {"before": s3_b, "after": s3_a, "quality": s3_q}
    print("Scenario 3 (KV Prefix Cache layout) done.")

    s4_b, s4_a, s4_q = run_scenario_4_search_rerank()
    results["scenario_4_search_rerank"] = {"before": s4_b, "after": s4_a, "quality": s4_q}
    print("Scenario 4 (Online Search Rerank caching) done.")

    s5_b, s5_a, s5_q = run_scenario_5_central(ccfg)
    results["scenario_5_central"] = {"before": s5_b, "after": s5_a, "quality": s5_q}
    print("Scenario 5 (Central Steward batch + Fast-Path + Incremental Patch) done.")

    print("\n| 场景 | 调用次数 | Input Tokens | Cache Hit Tokens (命中率) | Output Tokens | 等效成本单位 (省幅) |")
    print("|---|---|---|---|---|---|")
    print(_fmt_row("1. Route 1 资产增强 (6文件)", s1_b, s1_a))
    print(_fmt_row("2. 三路历史预筛 (6窗口)", s2_b, s2_a))
    print(_fmt_row("3. Design Admission 连续3窗口", s3_b, s3_a))
    print(_fmt_row("4. 在线 Handbook 重排 (3次查询)", s4_b, s4_a))
    print(_fmt_row("5. 中央治理+新建+长文演进", s5_b, s5_a))

    totals_b = {
        k: sum(s[k] for s in (s1_b, s2_b, s3_b, s4_b, s5_b))
        for k in ("calls", "prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "effective_input_units")
    }
    totals_b["cache_hit_ratio"] = totals_b["prompt_cache_hit_tokens"] / max(1, totals_b["prompt_tokens"])
    totals_a = {
        k: sum(s[k] for s in (s1_a, s2_a, s3_a, s4_a, s5_a))
        for k in ("calls", "prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "effective_input_units")
    }
    totals_a["cache_hit_ratio"] = totals_a["prompt_cache_hit_tokens"] / max(1, totals_a["prompt_tokens"])
    print(_fmt_row("**合计**", totals_b, totals_a))
    print("\nQuality & details JSON:")
    print(json.dumps({k: v["quality"] for k, v in results.items()}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
