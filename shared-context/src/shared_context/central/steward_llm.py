from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import request

CENTRAL_STEWARD_SCHEMA_VERSION = "central_steward.v2"


class CentralStewardLLMError(RuntimeError):
    """Central Steward LLM 治理不可完成时的统一异常。"""


class CentralStewardLLMUnavailable(CentralStewardLLMError):
    """模型配置缺失、网络或服务不可用。"""


class CentralStewardLLMInvalidResponse(CentralStewardLLMError):
    """模型返回了无法解析或不符合 JSON 契约的内容。"""


@dataclass
class LLMConfig:
    endpoint: str
    model: str
    api_key_env: str = "CHAT_API_KEY"

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key)

    @property
    def api_key(self) -> str:
        direct = os.environ.get("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", "").strip()
        if direct:
            return direct
        return os.environ.get(self.api_key_env, "").strip()


def load_llm_config() -> LLMConfig:
    load_env_file()
    endpoint = os.environ.get("SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT") or os.environ.get("CHAT_ENDPOINT") or "https://aicode-api.gz4399.com/api"
    model = os.environ.get("SHARED_CONTEXT_CENTRAL_LLM_MODEL") or os.environ.get("CHAT_MODEL") or "gpt-5.5"
    api_key_env = os.environ.get("SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV", "CHAT_API_KEY")
    return LLMConfig(endpoint=endpoint, model=model, api_key_env=api_key_env)


def chat_completions_url(endpoint: str) -> str:
    normalized = endpoint.rstrip("/")
    return normalized if normalized.endswith("/chat/completions") else f"{normalized}/chat/completions"


def load_env_file() -> None:
    """加载显式配置或项目目录中的 .env；不覆盖进程已有环境变量。"""
    original_keys = set(os.environ)
    loaded: dict[str, str] = {}
    for env_path in env_file_candidates():
        if not env_path.exists():
            continue
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in original_keys and usable_env_value(value):
                loaded[key] = value
    os.environ.update(loaded)


def env_file_candidates() -> list[Path]:
    candidates: list[Path] = []
    explicit_team = os.environ.get("SHARED_CONTEXT_TEAM_ENV_FILE", "").strip()
    if explicit_team:
        candidates.append(Path(explicit_team).expanduser())
    if auto_env_file_discovery_enabled():
        for directory in [Path.cwd(), *Path.cwd().parents]:
            candidates.append(directory / "shared-context.team.env")
        for directory in Path(__file__).resolve().parents:
            candidates.append(directory / "shared-context.team.env")
    explicit = os.environ.get("SHARED_CONTEXT_ENV_FILE", "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())
    if auto_env_file_discovery_enabled():
        for directory in [Path.cwd(), *Path.cwd().parents]:
            candidates.append(directory / ".env")
        for directory in Path(__file__).resolve().parents:
            candidates.append(directory / ".env")
    result: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append(candidate)
    return result


def auto_env_file_discovery_enabled() -> bool:
    value = os.environ.get("SHARED_CONTEXT_AUTOLOAD_ENV_FILES", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def usable_env_value(value: str) -> bool:
    normalized = value.strip()
    if not normalized:
        return False
    lowered = normalized.lower()
    if lowered in {"replace-with-your-api-key", "your-api-key", "your-model", "your-endpoint"}:
        return False
    return "your-openai-compatible-endpoint.example" not in lowered


def central_llm_timeout_seconds(default: float = 45.0) -> float:
    raw = os.environ.get("SHARED_CONTEXT_CENTRAL_LLM_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return default
    try:
        return max(5.0, min(300.0, float(raw)))
    except ValueError:
        return default


def llm_doctor(check_connection: bool = False, timeout: float | None = None) -> dict:
    config = load_llm_config()
    payload = {
        "required": True,
        "status": "ready" if config.has_api_key else "missing_api_key",
        "endpoint_configured": bool(config.endpoint),
        "endpoint": config.endpoint,
        "chat_completions_url": chat_completions_url(config.endpoint) if config.endpoint else "",
        "model": config.model,
        "api_key_env": config.api_key_env,
        "api_key_present": config.has_api_key,
        "direct_key_env": "SHARED_CONTEXT_CENTRAL_LLM_API_KEY",
        "role": "central_steward_governance",
        "capabilities": [
            "summary",
            "tags_intents",
            "examples",
            "applicability_boundaries",
            "view_routing",
            "duplicate_risk_conflict_hints",
            "rerank",
            "maintenance_action",
            "project_match",
            "capability_promotion",
        ],
        "note": "Central Steward LLM 是中央服必需能力。工程层只校验 schema、权限边界、落盘和审计；缺 key 或调用失败时资源挂起等待重试，不走关键词规则分类。",
    }
    if check_connection:
        if not config.has_api_key:
            payload["connection"] = {"status": "skipped", "reason": f"api_key_missing:{config.api_key_env}"}
        else:
            try:
                payload["connection"] = central_steward_ping(timeout=timeout)
            except CentralStewardLLMError as exc:
                payload["connection"] = {"status": "failed", "reason": str(exc)}
                payload["status"] = "unreachable"
    return payload


def central_steward_ping(timeout: float | None = None) -> dict[str, Any]:
    started = time.monotonic()
    response = central_steward_json(
        "doctor_ping",
        {
            "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
            "resource": {
                "resource_id": "doctor_ping_resource",
                "resource_type": "workflow",
                "title": "Central Steward 连通性测试",
                "description": "只用于检查 chat completions endpoint 是否可用。",
                "owner_user_id": "doctor",
                "space": "team",
                "visibility": "team",
                "workspace_id": "",
                "source": {
                    "source_type": "diagnostic",
                    "relative_path": "",
                    "path_display": "diagnostic",
                    "repo_fingerprint": "",
                    "metadata": {},
                },
                "content_index": {
                    "summary": "测试中央服 LLM 是否能返回 JSON。",
                    "tags": ["diagnostic"],
                    "intents": ["连通性测试"],
                    "examples": ["检查 Central Steward LLM 配置"],
                },
                "quality": {"confidence": 0.7, "review_state": "diagnostic"},
                "access": {"discover": ["team:diagnostic"], "read": ["team:diagnostic"], "publish_state": "shared"},
            },
            "matched_project": None,
            "known_projects": [],
            "existing_resources": [],
            "engineering_boundaries": {
                "allowed_view_routes": ["projects", "users", "capabilities"],
                "raw_source_text_is_not_available": True,
                "diagnostic_request": True,
            },
        },
        timeout=timeout,
    )
    return {
        "status": "ok",
        "latency_ms": round((time.monotonic() - started) * 1000),
        "json_object": True,
        "response_keys": sorted(response.keys()),
    }


def central_steward_json(task: str, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
    config = load_llm_config()
    if not config.has_api_key:
        raise CentralStewardLLMUnavailable(f"api_key_missing:{config.api_key_env}")
    request_timeout = timeout if timeout is not None else central_llm_timeout_seconds()
    endpoint = config.endpoint.rstrip("/")
    url = chat_completions_url(endpoint)
    body = {
        "model": config.model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是 shared-context 的 Central Steward（中央仓库管理员）。"
                    "你是必需的服务器侧治理 LLM，不是可选增强。"
                    "只能基于给定 Manifest 的安全元数据输出严格 JSON，"
                    "不要要求人工审核，不要输出解释文本，不要假设你读取了源文件全文。"
                    "如果 Manifest 中已有客户端预处理的 summary、tags、intents、examples、project_context_role 或 evidence，"
                    "应优先复用并做治理级归一化，不要把中央服当作逐文件正文摘要器；"
                    "你重点负责中央服治理：视图分流、去重、风险、冲突、适用边界、推荐理由和维护动作；"
                    "分类、摘要、标签、意图、使用示例、适用边界、重复提示、风险提示和维护动作都由你最终校正；"
                    "view_route=projects 表示资源服务某个项目维度，不等于公共项目；"
                    "view_route=capabilities 只用于跨项目可复用的 workflow、skill、checklist、prompt、方法或团队能力；"
                    "资源位于项目目录、.cursor/rules 或 .cursor/skills，不必然等于 projects；"
                    "如果 title/tags/intents/description 表明它是可复用 workflow、skill、方法论、demo/MVP/研究/学习/拆解流程，"
                    "应优先进入 capabilities，并在 applicability/anti_applicability 中说明项目适用边界；"
                    "view_route=users 用于个人 artifact、个人备注、归属不清或不宜团队推广的资源；"
                    "公共项目身份由工程层和负责人确认，不由你直接确认；"
                    "低置信度时给出较低 confidence，工程层会挂起等待重试；"
                    "risk_flags 会影响推荐排序并生成后续维护任务；"
                    "duplicate_hint 会生成 merge proposal 维护任务，但不会自动合并；"
                    "maintenance_actions 会进入中央服维护队列，请输出可执行的治理建议；"
                    "当 task=classify_resources_batch 时，必须输出 {schema_version, decisions[]}，"
                    "decisions 中每个 resource_id 恰好对应输入 resources[] 中的一个资源；"
                    "批量治理时不要在每条 decision 中重复 related_resources，只输出该资源自己的治理结论；"
                    "工程层只会做 schema 校验、权限边界和落盘。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "task": task,
                        "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
                        "output_contract": (
                            "task=classify_resource 时，直接在顶层输出 single_resource 字段集合，不要包在 single_resource 键下；"
                            "task=classify_resources_batch 时，顶层输出 schema_version 和 decisions[]。"
                        ),
                        "allowed_schema": {
                            "single_resource": {
                                "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
                                "summary": "string",
                                "tags": ["string"],
                                "intents": ["string"],
                                "examples": ["string"],
                                "view_route": "projects|users|capabilities",
                                "reason": "string",
                                "recommend_reason": "string",
                                "applicability": ["string"],
                                "anti_applicability": ["string"],
                                "risk_flags": ["string"],
                                "confidence": "number",
                                "maintenance_actions": [
                                    {
                                        "action_type": "review|merge|deprecate|refresh|promote|split|owner_confirm",
                                        "reason": "string",
                                        "priority": "low|normal|high"
                                    }
                                ],
                                "duplicate_hint": {
                                    "resource_ids": ["string"],
                                    "confidence": "number",
                                    "reason": "string"
                                },
                            },
                            "batch_resource": {
                                "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
                                "decisions": [
                                    {
                                        "resource_id": "string",
                                        "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
                                        "summary": "string",
                                        "tags": ["string"],
                                        "intents": ["string"],
                                        "examples": ["string"],
                                        "view_route": "projects|users|capabilities",
                                        "reason": "string",
                                        "recommend_reason": "string",
                                        "applicability": ["string"],
                                        "anti_applicability": ["string"],
                                        "risk_flags": ["string"],
                                        "confidence": "number",
                                        "maintenance_actions": [
                                            {
                                                "action_type": "review|merge|deprecate|refresh|promote|split|owner_confirm",
                                                "reason": "string",
                                                "priority": "low|normal|high"
                                            }
                                        ],
                                        "duplicate_hint": {
                                            "resource_ids": ["string"],
                                            "confidence": "number",
                                            "reason": "string"
                                        },
                                    }
                                ],
                            },
                        },
                        "decision_rules": {
                            "summary": "用一句话说明资源能帮 Agent 做什么，不要声称读过原文。",
                            "tags": "使用稳定、短小、可复用的中文或英文标签，避免同义词膨胀。",
                            "intents": "写成用户会提出的任务意图，例如 方案整理、规则遵循、需求评审。",
                            "examples": "给 1-3 个短使用场景，必须基于 manifest 安全元数据。",
                            "view_route": {
                                "projects": "项目规则、项目文档、项目经验或带 workspace/repo 身份的资源。",
                                "capabilities": "跨项目复用能力、workflow、skill、checklist、prompt、方法论。",
                                "users": "个人产出、个人备注、归属不清、低置信度或不宜推广资源。"
                            },
                            "confidence": "0.75 以上表示可直接应用；0.45-0.75 表示可应用但应保守；低于 0.45 表示证据不足。",
                            "risk_flags": "只在权限、敏感、过期、冲突、重复、范围不明等实际风险存在时输出。",
                            "duplicate_hint": "只能引用 existing_resources 中真实存在的 resource_id。",
                            "maintenance_actions": "输出可执行维护动作，例如 merge、refresh、deprecate、split、promote、owner_confirm；不要把人工审核作为主流程阻塞。",
                            "batch": "task=classify_resources_batch 时输出 decisions[]；每个输入资源都必须有一条 decision；duplicate_hint 只能引用 related_resources 或 existing_resources 中的真实 resource_id。"
                        },
                        "payload": payload,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
    }
    req = request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        },
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=request_timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    except Exception as exc:
        raise CentralStewardLLMUnavailable(f"llm_request_failed:{type(exc).__name__}") from exc
    parsed = parse_json_content(content)
    if parsed is None:
        raise CentralStewardLLMInvalidResponse("json_object_required")
    return parsed


def central_search_rerank_json(query: str, query_plan: dict[str, Any], candidates: list[dict[str, Any]], timeout: float = 6.0) -> dict[str, Any]:
    config = load_llm_config()
    if not config.has_api_key:
        raise CentralStewardLLMUnavailable(f"api_key_missing:{config.api_key_env}")
    url = chat_completions_url(config.endpoint.rstrip("/"))
    body = {
        "model": config.model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是 shared-context 的使用端搜索重排器。"
                    "你只能基于给定 compact candidates 的标题、摘要、标签、意图、示例和风险做排序。"
                    "不要假设你读取了资源正文，不要改变权限，不要加入候选列表之外的 resource_id。"
                    "输出严格 JSON：resource_ids 按最相关到最不相关排序，reason 用一句话说明排序依据。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "task": "search_rerank",
                        "query": query,
                        "query_plan": query_plan,
                        "allowed_schema": {
                            "resource_ids": ["string"],
                            "reason": "string",
                        },
                        "candidates": candidates,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    req = request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        },
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    except Exception as exc:
        raise CentralStewardLLMUnavailable(f"search_rerank_failed:{type(exc).__name__}") from exc
    parsed = parse_json_content(content)
    if parsed is None:
        raise CentralStewardLLMInvalidResponse("search_rerank_json_object_required")
    return parsed


def central_design_search_json(
    query: str,
    query_plan: dict[str, Any],
    candidates: list[dict[str, Any]],
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Judge design queries using only prefiltered Artifact/Note candidates and bounded excerpts."""
    config = load_llm_config()
    if not config.has_api_key:
        raise CentralStewardLLMUnavailable(f"api_key_missing:{config.api_key_env}")
    body = {
        "model": config.model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是 shared-context 的设计方案使用端判断器。工程层已经完成权限过滤和 top K 候选筛选。"
                    "你只能使用给定候选的 compact 摘要和有限演进片段，不能加入候选之外的 resource_id，不能假设读取了原始聊天，"
                    "不能改变权限。design_artifact 是真实 Markdown 方案的 Manifest，design_evolution 是原因与演进 Note。"
                    "用户问当前实际方案时优先 design_artifact；问为什么或模块为何改动时优先 design_evolution，并用同对象 artifact 佐证。"
                    "不能声称中央已读取 design_artifact 原文；只能依据其摘要，实际原文由使用端在本地 checkout 中读取。严格输出 JSON。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "task": "design_artifact_and_evolution_candidate_judgment",
                        "query": query,
                        "query_plan": query_plan,
                        "allowed_schema": {
                            "resource_ids": ["string"],
                            "reason": "string",
                            "candidate_reasons": {"resource_id": "short string"},
                        },
                        "limits": {
                            "candidate_count": len(candidates),
                            "snippets_are_bounded": True,
                            "raw_transcript_available": False,
                        },
                        "candidates": candidates,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    req = request.Request(
        chat_completions_url(config.endpoint.rstrip("/")),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    except Exception as exc:
        raise CentralStewardLLMUnavailable(f"design_search_failed:{type(exc).__name__}") from exc
    parsed = parse_json_content(content)
    if parsed is None:
        raise CentralStewardLLMInvalidResponse("design_search_json_object_required")
    return parsed


def central_design_proposal_json(payload: dict[str, Any], timeout: float = 120.0) -> dict[str, Any]:
    """Reconcile one bounded local proposal into a central canonical design object."""

    config = load_llm_config()
    if not config.has_api_key:
        raise CentralStewardLLMUnavailable(f"api_key_missing:{config.api_key_env}")
    body = {
        "model": config.model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是 shared-context 中央 Design Canonical Steward。输入只有本地插件生成的有界 Design Change Proposal、"
                    "同 governed scope 的当前 canonical Note 和 compact artifact members，没有原始聊天或项目文件正文。"
                    "你负责跨窗口、Codex/Cursor/Claude Code 和设备，把同一上层对象的兼容变化合并为统一当前摘要与演进；"
                    "局部路由、组件、动画等若不改变父对象边界，只能 member_only 或 reject，不能创建独立资源。"
                    "面向开发者的 Codex/Cursor/Claude skill、开发守门 Agent、代码审查或测试评测工具、个人开发工作流默认 reject；"
                    "只有提案证据明确证明它本身是交付给最终用户的产品能力时才可 create/merge，不能因服务某项目开发而当作该项目产品设计。"
                    "冲突变化必须 conflict，不能静默覆盖。不能改变 scope、ACL、official 状态或引用输入之外的路径。严格输出 JSON。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "task": "reconcile_design_change_proposal_into_canonical_note",
                        "allowed_schema": {
                            "decision": "create|merge|member_only|noop|reject|conflict",
                            "reason": "short string",
                            "confidence": "number 0..1",
                            "canonical_name": "string",
                            "matched_canonical_resource_id": "one related_canonical_candidates resource_id or empty",
                            "object_key": "stable key from proposal/current canonical",
                            "object_level": "product|capability|system|framework|cross_cutting_contract|visual_system",
                            "summary": "merged current state for create/merge",
                            "evolution_text": "merged meaningful evolution for create/merge",
                            "artifact_members": [
                                {
                                    "relative_path": "allowed proposal path",
                                    "content_hash": "string",
                                    "title": "string",
                                    "document_role": "string",
                                    "module_terms": ["string"],
                                }
                            ],
                            "conflict_summary": "required for conflict",
                        },
                        "rules": {
                            "closed_scope": "不能改变 governed_scope_type/governed_scope_id。",
                            "closed_identity": "有 current_canonical 时必须保持其 object_key；若 related_canonical_candidates 中确为同一对象，可选择其 resource_id 并保持该对象 key；否则使用 proposal object_key。",
                            "member_paths": "artifact_members 只能使用 allowed_artifact_members 中的 relative_path。",
                            "granularity": "child_detail/insufficient proposal 不能 create 独立资源。",
                            "no_change": "提案信息已经被 current_canonical 完整吸收且没有新增 artifact member、边界、原因或现状时必须 noop；不能只因重新措辞就 merge 并生成新 revision。",
                            "developer_tooling": "开发 skill、守门 Agent、测试评测工具和个人开发工作流默认 reject；面向最终用户的产品能力必须由提案明确举证。",
                            "evolution": "只保留影响上层设计的变化原因，不写开发流水或逐行 diff。",
                            "privacy": "不输出原始聊天、绝对路径、密钥或思维链。",
                        },
                        "payload": payload,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    req = request.Request(
        chat_completions_url(config.endpoint.rstrip("/")),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=max(20.0, min(300.0, float(timeout)))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    except Exception as exc:
        raise CentralStewardLLMUnavailable(f"design_proposal_governance_failed:{type(exc).__name__}") from exc
    parsed = parse_json_content(content)
    if parsed is None:
        raise CentralStewardLLMInvalidResponse("design_proposal_json_object_required")
    return parsed


def parse_json_content(content: str) -> dict[str, Any] | None:
    text = content.strip()
    if not text:
        return None
    if text.startswith("```"):
        lines = [line for line in text.splitlines() if not line.strip().startswith("```")]
        text = "\n".join(lines).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
