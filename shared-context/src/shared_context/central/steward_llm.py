from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, Mapping
from urllib import request
from urllib.error import HTTPError, URLError

from ..contracts.http_client import read_json_response
from ..contracts.paths import default_home
from ..contracts.query import validate_search_query
from ..contracts.structured_outputs import (
    StructuredOutputError,
    prepare_structured_chat_body,
    array_schema,
    strict_object,
    strict_response_format,
    string_array_schema,
    string_schema,
    structured_api_url,
    structured_output_from_chat_completion,
    structured_chat_completions_url,
    structured_output_mode,
)
from ..member_settings import API_KEY_NAME, PLUGIN_PREFIX, read_member_env, validate_endpoint

CENTRAL_STEWARD_SCHEMA_VERSION = "central_steward.v2"
DEFAULT_CENTRAL_STEWARD_MAX_COMPLETION_TOKENS = 4_000
DEFAULT_DESIGN_CANONICAL_MAX_COMPLETION_TOKENS = 32_000
DEFAULT_USER_KNOWLEDGE_MAX_COMPLETION_TOKENS = 32_000
DEFAULT_CANONICAL_LLM_TIMEOUT_SECONDS = 180.0
USER_KNOWLEDGE_CANONICAL_CONTRACT = (
    "user_knowledge_canonical_maintenance.v3"
)

# A broad Handbook recall runs inside the Assist checkpoint's much smaller
# end-to-end budget.  Keep the provider cap independent for direct browsing,
# but when the caller supplies its remaining budget leave enough wall-clock
# time for the broker response, deterministic ordering and the subsequent
# exact read.
HANDBOOK_RERANK_PROVIDER_TIMEOUT_SECONDS = 6.0
HANDBOOK_RERANK_ASSIST_PROVIDER_TIMEOUT_SECONDS = 1.20
HANDBOOK_RERANK_POST_RESPONSE_RESERVE_SECONDS = 0.70
HANDBOOK_RERANK_MIN_PROVIDER_TIMEOUT_SECONDS = 0.05
HANDBOOK_RERANK_MAX_CALLER_BUDGET_MS = 120_000


def _provider_failure_kind(exc: Exception) -> str:
    """Return a bounded diagnostic without persisting provider response bodies."""

    if isinstance(exc, HTTPError):
        return f"HTTPError:{exc.code}"
    if isinstance(exc, URLError):
        reason = (
            type(exc.reason).__name__
            if getattr(exc, "reason", None) is not None
            else "unknown"
        )
        return f"URLError:{reason}"
    return type(exc).__name__


def _provider_failure_diagnostic(exc: Exception, started: float) -> str:
    """Keep the transport class and bounded latency, never the response body."""

    elapsed_ms = max(0, round((time.monotonic() - started) * 1000))
    return f"{_provider_failure_kind(exc)}:elapsed_ms={elapsed_ms}"

CENTRAL_STEWARD_SYSTEM_PROMPT = (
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
    "view_route=users 用于个人 artifact、个人备注、归属不清或不宜团队推广的资源。"
    "公共项目身份由工程层和负责人确认，不由你直接确认；"
    "低置信度时给出较低 confidence，工程层会挂起等待重试；"
    "risk_flags 会影响推荐排序并生成后续维护任务；"
    "duplicate_hint 会生成 merge proposal 维护任务，但不会自动合并；"
    "maintenance_actions 会进入中央服维护队列，请输出可执行的治理建议；"
    "当 task=classify_resources_batch 时，必须输出 {schema_version, decisions[]}，"
    "decisions 中每个 resource_id 恰好对应输入 resources[] 中的一个资源；"
    "批量治理时不要在每条 decision 中重复 related_resources，只输出该资源自己的治理结论；"
    "工程层只做 schema 校验、权限边界和落盘。"
)


def central_steward_messages(
    task: str,
    payload: dict[str, Any],
) -> list[dict[str, str]]:
    """Build the exact provider input without config, filesystem or secrets."""

    envelope = {
        "task": task,
        "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
        "output_schema_enforced_by_provider": True,
        "output_contract": (
            "task=classify_resource 时，直接在顶层输出 single_resource 字段集合，不要包在 single_resource 键下；"
            "task=classify_resources_batch 时，顶层输出 schema_version 和 decisions[]。"
        ),
        "decision_rules": {
            "summary": "用一句话说明资源能帮 Agent 做什么，不声称读过原文。",
            "tags": (
                "使用可直接用于搜索召回的稳定领域词、对象名或常用别名；"
                "避免同义词膨胀，禁止工作、任务、文件、项目等泛词。"
            ),
            "intents": (
                "写成‘动作 + 对象’的短搜索意图，例如整理异步方案、遵循服务端规则、评审登录流程；"
                "不要写完整背景句或使用场景说明。"
            ),
            "examples": "给 1-3 个短使用场景，必须基于 manifest 安全元数据。",
            "view_route": {
                "projects": "项目规则、项目文档、项目经验或带 workspace/repo 身份的资源。",
                "capabilities": "跨项目复用能力、workflow、skill、checklist、prompt、方法论。",
                "users": "个人产出、个人备注、归属不清、低置信度或不宜推广资源。",
            },
            "confidence": "0.75 以上表示可直接应用；0.45-0.75 表示可应用但应保守；低于 0.45 表示证据不足。",
            "risk_flags": "只在权限、敏感、过期、冲突、重复、范围不明等实际风险存在时输出。",
            "duplicate_hint": "只能引用 existing_resources 中真实存在的 resource_id。",
            "maintenance_actions": "输出可执行维护动作，例如 merge、refresh、deprecate、split、promote、owner_confirm；不要把人工审核作为主流程阻塞。",
            "batch": "task=classify_resources_batch 时输出 decisions[]；每个输入资源都必须有一条 decision；duplicate_hint 只能引用 related_resources 或 existing_resources 中的真实 resource_id。",
        },
        "payload": payload,
    }
    return [
        {"role": "system", "content": CENTRAL_STEWARD_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(envelope, ensure_ascii=False),
        },
    ]


def central_steward_decision_response_schema(
    *,
    include_resource_id: bool = False,
) -> dict[str, Any]:
    maintenance_action = strict_object(
        {
            "action_type": string_schema(
                enum=[
                    "review",
                    "merge",
                    "deprecate",
                    "refresh",
                    "promote",
                    "split",
                    "owner_confirm",
                ]
            ),
            "reason": string_schema(),
            "priority": string_schema(enum=["low", "normal", "high"]),
        }
    )
    duplicate_hint = strict_object(
        {
            "resource_ids": string_array_schema(),
            "confidence": {"type": "number"},
            "reason": string_schema(),
        }
    )
    properties: dict[str, dict[str, Any]] = {
        "schema_version": string_schema(
            enum=[CENTRAL_STEWARD_SCHEMA_VERSION]
        ),
        "summary": string_schema(),
        "tags": string_array_schema(),
        "intents": string_array_schema(),
        "examples": string_array_schema(),
        "view_route": string_schema(
            enum=["projects", "users", "capabilities"]
        ),
        "reason": string_schema(),
        "recommend_reason": string_schema(),
        "applicability": string_array_schema(),
        "anti_applicability": string_array_schema(),
        "risk_flags": string_array_schema(),
        "confidence": {"type": "number"},
        "maintenance_actions": array_schema(maintenance_action),
        "duplicate_hint": duplicate_hint,
    }
    if include_resource_id:
        properties = {
            "resource_id": string_schema(),
            **properties,
        }
    return strict_object(properties)


def central_steward_response_schema(
    task: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if task != "classify_resources_batch":
        return central_steward_decision_response_schema()
    del payload
    return strict_object(
        {
            "schema_version": string_schema(
                enum=[CENTRAL_STEWARD_SCHEMA_VERSION]
            ),
            "decisions": array_schema(
                central_steward_decision_response_schema(
                    include_resource_id=True,
                )
            ),
        }
    )


def central_rank_response_schema(
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    del candidates
    return strict_object(
        {
            "resource_ids": array_schema(
                string_schema()
            ),
            "reason": string_schema(),
        }
    )


def central_design_canonical_response_schema(
    payload: dict[str, Any],
) -> dict[str, Any]:
    del payload
    normalized = strict_object(
        {
            "title": string_schema(),
            "description": string_schema(),
            "summary": string_schema(),
            "tags": string_array_schema(),
            "intents": string_array_schema(),
            "object_aliases": string_array_schema(),
            "module_terms": string_array_schema(),
            "evolution_excerpt": string_schema(),
        }
    )
    search_projection = strict_object(
        {
            "subject": string_schema(),
            "summary": string_schema(),
            "evolution_excerpt": string_schema(),
            "module_terms": string_array_schema(),
            "tags": string_array_schema(),
            "intents": string_array_schema(),
            "question_types": string_array_schema(),
        }
    )
    return strict_object(
        {
            "decision": string_schema(
                enum=["new", "evolve", "duplicate", "conflict", "supersede"]
            ),
            "target_candidate_id": string_schema(),
            "merged_content": string_schema(),
            "normalized": normalized,
            "search_projection": search_projection,
            "stale_base_action": string_schema(
                enum=["conflict", "rebase", "review"]
            ),
            "reason": string_schema(),
        }
    )


def central_user_knowledge_response_schema(
    payload: dict[str, Any],
) -> dict[str, Any]:
    del payload
    canonical_projection = strict_object(
        {
            "title": string_schema(),
            "summary": string_schema(),
            "person_specific_delta": string_schema(),
            "domain_tags": string_array_schema(),
            "transferable_application_contexts": string_array_schema(),
            "origin_examples": string_array_schema(),
            "problem_types": string_array_schema(),
            "question_types": string_array_schema(),
            "future_use_questions": string_array_schema(),
        }
    )
    return strict_object(
        {
            "reuse_review": strict_object({
                "alternate_task": string_schema(),
                "changed_action": string_schema(),
                "boundary": string_schema(),
            }),
            "decision": string_schema(
                enum=[
                    "new",
                    "evolve",
                    "duplicate",
                    "new_sense",
                    "conflict",
                    "supersede",
                    "reclassify",
                ]
            ),
            "route_classification": string_schema(
                enum=[
                    "person_knowledge",
                    "project_or_route_knowledge",
                    "generic_knowledge",
                ]
            ),
            "candidate_canonical_resource_id": string_schema(),
            "canonical_content": string_schema(),
            "canonical_projection": canonical_projection,
            "reason": string_schema(),
        }
    )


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
    api_key_env: str = "SHARED_CONTEXT_CENTRAL_LLM_API_KEY"
    key_source: str = "env"

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key)

    @cached_property
    def api_key(self) -> str:
        if self.key_source == "env":
            return os.environ.get(self.api_key_env, "").strip()
        if self.key_source != "member":
            return ""
        try:
            values = read_member_env(default_home() / "member.env")
            if values.get(PLUGIN_PREFIX + "API_PROTOCOL", "chat_completions") != "chat_completions":
                return ""
            endpoint = validate_endpoint(values.get(PLUGIN_PREFIX + "ENDPOINT", ""))
            if structured_api_url(endpoint) != chat_completions_url(self.endpoint):
                return ""
        except (OSError, ValueError):
            return ""
        reference = values.get(PLUGIN_PREFIX + "API_KEY_ENV", API_KEY_NAME)
        key = values.get(reference, "").strip()
        return key if usable_env_value(key) else ""


def load_llm_config() -> LLMConfig:
    load_env_file()
    endpoint = os.environ.get("SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT", "").strip()
    model = os.environ.get("SHARED_CONTEXT_CENTRAL_LLM_MODEL", "").strip()
    source = os.environ.get("SHARED_CONTEXT_CENTRAL_LLM_KEY_SOURCE", "env").strip().lower()
    if source not in {"env", "member"}:
        source = "invalid"
    api_key_env = API_KEY_NAME if source == "member" else os.environ.get(
        "SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV",
        "SHARED_CONTEXT_CENTRAL_LLM_API_KEY",
    )
    return LLMConfig(endpoint=endpoint, model=model, api_key_env=api_key_env, key_source=source)


def chat_completions_url(endpoint: str) -> str:
    return structured_chat_completions_url(endpoint)


def require_llm_configuration(config: LLMConfig) -> None:
    if not config.has_api_key:
        raise CentralStewardLLMUnavailable(f"api_key_missing:{config.api_key_env}")
    if not config.endpoint or not config.model:
        raise CentralStewardLLMUnavailable("central_llm_endpoint_or_model_missing")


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
        "key_source": config.key_source,
        "api_key_env": config.api_key_env,
        "api_key_present": config.has_api_key,
        "direct_key_env": "SHARED_CONTEXT_CENTRAL_LLM_API_KEY",
        "role": "central_steward_governance",
        "structured_outputs": structured_output_mode(config.endpoint),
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
            "artifact_manifest_governance",
            "design_canonical_merge",
            "user_knowledge_canonical_merge",
            "user_handbook_bounded_rerank",
        ],
        "note": "Central Steward LLM 是中央服必需能力。工程层只校验 schema、权限边界、落盘和审计；缺 key 或调用失败时资源挂起等待重试，不走关键词规则分类。",
    }
    if config.has_api_key and (not config.endpoint or not config.model):
        payload["status"] = "missing_configuration"
    if check_connection:
        if not config.has_api_key:
            payload["connection"] = {"status": "skipped", "reason": f"api_key_missing:{config.api_key_env}"}
        elif not config.endpoint or not config.model:
            payload["connection"] = {"status": "skipped", "reason": "central_llm_endpoint_or_model_missing"}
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
        "structured_outputs_strict": True,
        "response_keys": sorted(response.keys()),
    }


def central_steward_json(
    task: str,
    payload: dict[str, Any],
    timeout: float | None = None,
    *,
    max_completion_tokens: int = DEFAULT_CENTRAL_STEWARD_MAX_COMPLETION_TOKENS,
) -> dict[str, Any]:
    config = load_llm_config()
    completion_limit = int(max_completion_tokens)
    if completion_limit <= 0:
        raise ValueError("central_steward_completion_token_limit_required")
    request_timeout = timeout if timeout is not None else central_llm_timeout_seconds()
    endpoint = config.endpoint.rstrip("/")
    url = chat_completions_url(endpoint)
    body = {
        "model": config.model,
        "messages": central_steward_messages(task, payload),
        "temperature": 0.1,
        "response_format": strict_response_format(
            task,
            central_steward_response_schema(task, payload),
        ),
        "max_completion_tokens": completion_limit,
    }
    require_llm_configuration(config)
    body = prepare_structured_chat_body(config.endpoint, body)
    req = request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        },
        method="POST",
    )
    started = time.monotonic()
    try:
        with request.urlopen(req, timeout=request_timeout) as resp:
            data = read_json_response(
                resp,
                timeout_seconds=request_timeout,
                started_monotonic=started,
            )
        return structured_output_from_chat_completion(data, request_body=body)
    except StructuredOutputError as exc:
        raise CentralStewardLLMInvalidResponse(str(exc)) from exc
    except Exception as exc:
        raise CentralStewardLLMUnavailable(
            f"llm_request_failed:{_provider_failure_kind(exc)}"
        ) from exc


def central_steward_input_upper_bound(
    task: str,
    payload: dict[str, Any],
) -> int:
    """Conservative input budget units from the exact dispatch messages.

    UTF-8 bytes are a hard upper bound for tokenizer units and include the
    fixed system prompt, schema and decision rules.  The request builder is the
    same code path used by dispatch, so estimator drift cannot omit a newly
    added envelope field.
    """

    request_contract = {
        "messages": central_steward_messages(task, payload),
        "response_format": strict_response_format(
            task,
            central_steward_response_schema(task, payload),
        ),
    }
    request_contract = prepare_structured_chat_body(
        load_llm_config().endpoint,
        request_contract,
    )
    return max(
        1,
        len(
            json.dumps(
                request_contract,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ),
    )


def central_search_rerank_json(
    query: str,
    query_plan: dict[str, Any],
    candidates: list[dict[str, Any]],
    timeout: float = HANDBOOK_RERANK_PROVIDER_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    validate_search_query(query)
    config = load_llm_config()
    require_llm_configuration(config)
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
                        "output_schema_enforced_by_provider": True,
                        "candidates": candidates,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0.0,
        "response_format": strict_response_format(
            "central_search_rerank",
            central_rank_response_schema(candidates),
        ),
    }
    body = prepare_structured_chat_body(config.endpoint, body)
    req = request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        },
        method="POST",
    )
    if float(timeout) < HANDBOOK_RERANK_MIN_PROVIDER_TIMEOUT_SECONDS:
        raise CentralStewardLLMUnavailable(
            "search_rerank_deadline_exhausted"
        )
    started = time.monotonic()
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            data = read_json_response(
                resp,
                timeout_seconds=timeout,
                started_monotonic=started,
            )
        return structured_output_from_chat_completion(data, request_body=body)
    except StructuredOutputError as exc:
        raise CentralStewardLLMInvalidResponse(str(exc)) from exc
    except TimeoutError as exc:
        raise CentralStewardLLMUnavailable(
            "search_rerank_deadline_exhausted"
        ) from exc
    except Exception as exc:
        raise CentralStewardLLMUnavailable(
            f"search_rerank_failed:{_provider_failure_kind(exc)}"
        ) from exc


def central_handbook_rerank(
    query: Mapping[str, Any],
    candidates: list[dict[str, Any]],
    *,
    remaining_budget_ms: int | None = None,
) -> dict[str, Any]:
    """Bounded User Handbook adapter for the central compact reranker.

    The caller's remaining budget is advisory transport metadata, not an
    authorization input.  It only bounds the provider call; ACL and exact
    revision checks remain in ``UserCollaborationHandbook.search``.
    """

    if remaining_budget_ms is None:
        raw_budget = query.get("_remaining_budget_ms")
        if raw_budget is not None:
            remaining_budget_ms = raw_budget
    query_text = str(query.get("text", "")).strip() or " ".join(
        str(item) for item in query.get("terms", []) if str(item).strip()
    )
    compact = [
        {
            "resource_id": str(item.get("candidate_ref_id", "")),
            "title": str(item.get("title", "")),
            "resource_type": str(item.get("resource_type", "")),
            "summary": str(item.get("summary", "")),
            "tags": [str(value) for value in item.get("domain_tags", [])][:12],
            "intents": [
                *[str(value) for value in item.get("question_types", [])][:8],
                *[str(value) for value in item.get("future_use_questions", [])][:8],
            ],
            "examples": [],
            "score": int(item.get("rank_score", 0) or 0),
            "risk_flags": [],
        }
        for item in candidates[:8]
        if str(item.get("candidate_ref_id", ""))
    ]
    try:
        caller_budget = None
        if remaining_budget_ms is not None:
            if (
                isinstance(remaining_budget_ms, bool)
                or not isinstance(remaining_budget_ms, int)
                or not 1 <= remaining_budget_ms <= HANDBOOK_RERANK_MAX_CALLER_BUDGET_MS
            ):
                raise ValueError("handbook_rerank_remaining_budget_invalid")
            caller_budget = remaining_budget_ms / 1000.0
        provider_timeout = HANDBOOK_RERANK_PROVIDER_TIMEOUT_SECONDS
        if caller_budget is not None:
            provider_timeout = min(
                HANDBOOK_RERANK_ASSIST_PROVIDER_TIMEOUT_SECONDS,
                caller_budget - HANDBOOK_RERANK_POST_RESPONSE_RESERVE_SECONDS,
            )
        if provider_timeout < HANDBOOK_RERANK_MIN_PROVIDER_TIMEOUT_SECONDS:
            return {
                "resource_ids": [],
                "ranking_resolution": "deadline_exhausted",
                "semantic_applied": False,
                "deterministic_fallback": False,
                "deadline_exhausted": True,
                "reason": "handbook_rerank_budget_exhausted_before_provider",
            }
        result = central_search_rerank_json(
            query_text,
            {
                "question_type": str(query.get("question_type", "")),
                "resource_types": [
                    str(item) for item in query.get("resource_types", [])
                ][:8],
                "work_domains": [
                    str(item) for item in query.get("work_domains", [])
                ][:8],
                "problem_types": [
                    str(item) for item in query.get("problem_types", [])
                ][:8],
            },
            compact,
            timeout=provider_timeout,
        )
    except CentralStewardLLMUnavailable as exc:
        reason = str(exc)
        deadline_exhausted = "deadline_exhausted" in reason
        return {
            "resource_ids": [],
            "ranking_resolution": (
                "deadline_exhausted"
                if deadline_exhausted
                else "deterministic_fallback"
            ),
            "semantic_applied": False,
            "deterministic_fallback": not deadline_exhausted,
            "deadline_exhausted": deadline_exhausted,
            "reason": reason or "handbook_rerank_unavailable",
        }
    except (CentralStewardLLMInvalidResponse, ValueError) as exc:
        return {
            "resource_ids": [],
            "ranking_resolution": "deterministic_fallback",
            "semantic_applied": False,
            "deterministic_fallback": True,
            "deadline_exhausted": False,
            "reason": f"{type(exc).__name__}:{exc}",
        }
    allowed = {item["resource_id"] for item in compact}
    resource_ids = [
        str(item)
        for item in result.get("resource_ids", [])
        if str(item) in allowed
    ]
    if not resource_ids:
        return {
            "resource_ids": [],
            "ranking_resolution": "deterministic_fallback",
            "semantic_applied": False,
            "deterministic_fallback": True,
            "deadline_exhausted": False,
            "reason": "handbook_rerank_returned_no_allowed_candidates",
        }
    return {
        "resource_ids": resource_ids,
        "ranking_resolution": "semantic_applied",
        "semantic_applied": True,
        "deterministic_fallback": False,
        "deadline_exhausted": False,
        "reason": "handbook_rerank_applied",
    }


def central_design_search_json(
    query: str,
    query_plan: dict[str, Any],
    candidates: list[dict[str, Any]],
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Judge design queries using only prefiltered Artifact/Note candidates and bounded excerpts."""
    validate_search_query(query)
    config = load_llm_config()
    require_llm_configuration(config)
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
                        "output_schema_enforced_by_provider": True,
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
        "response_format": strict_response_format(
            "central_design_search_judgment",
            central_rank_response_schema(candidates),
        ),
    }
    body = prepare_structured_chat_body(config.endpoint, body)
    req = request.Request(
        chat_completions_url(config.endpoint.rstrip("/")),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {config.api_key}"},
        method="POST",
    )
    started = time.monotonic()
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            data = read_json_response(
                resp,
                timeout_seconds=timeout,
                started_monotonic=started,
            )
        return structured_output_from_chat_completion(data, request_body=body)
    except StructuredOutputError as exc:
        raise CentralStewardLLMInvalidResponse(str(exc)) from exc
    except Exception as exc:
        raise CentralStewardLLMUnavailable(
            f"design_search_failed:{_provider_failure_kind(exc)}"
        ) from exc


def central_design_canonical_json(
    payload: dict[str, Any],
    timeout: float | None = None,
    *,
    max_completion_tokens: int = DEFAULT_DESIGN_CANONICAL_MAX_COMPLETION_TOKENS,
) -> dict[str, Any]:
    """Make one Design canonical decision after engineering ACL isolation."""

    config = load_llm_config()
    require_llm_configuration(config)
    completion_limit = int(max_completion_tokens)
    if completion_limit <= 0:
        raise ValueError("design_canonical_completion_token_limit_required")
    request_timeout = (
        timeout
        if timeout is not None
        else central_llm_timeout_seconds(DEFAULT_CANONICAL_LLM_TIMEOUT_SECONDS)
    )
    body = {
        "model": config.model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是 shared-context 的 Design Canonical Steward。工程层已经完成 ACL 隔离、候选上限、"
                    "精确 revision 读取和身份校验。你负责判断新建、演进、重复、冲突或取代，并在需要"
                    "创建 revision 时输出完整 canonical Markdown。不能加入候选列表外的 ID，不能改变"
                    "owner、ACL、governed scope、route scope、resource type 或 canonical identity。"
                    "只有 content_complete=true 的 target 才能用于 evolve/supersede；合并必须保留提案和"
                    "现有正文中仍有价值且不冲突的信息，无法安全合并就输出 conflict。duplicate 只绑定"
                    "现有候选，不创建正文。不要输出推理过程，严格输出 JSON。"
                    "当 proposal.change_kind=artifact_identity_rebind 时，本机已让受治理的 current-spec Artifact"
                    "从闭集候选中精确选择了原 Evolution，并且 proposal.canonical_resource_id 是原绑定；"
                    "此时必须对该绑定候选返回 evolve，保留完整演进正文，同时使用 proposal.design_object"
                    "纠正对象展示身份，不能因旧 key 不同另建资源或判 duplicate。"
                    "同一产品可以同时有产品、整体架构、子系统三个层级：共同产品名前缀和共同引用 Artifact 不是 duplicate 证据。"
                    "只有对象层级、未来问题和独有职责都相同才归并；产品回答价值闭环，架构回答整体实现，子系统回答局部职责。"
                    "normalized/search_projection 只能保留目标对象自身的名称、别名、职责、边界与专属模块词，"
                    "不得把 artifact_members 的全量标题和 module_terms 复制成父对象检索词。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "task": "design_canonical_decision.v1",
                        "output_schema_enforced_by_provider": True,
                        "engineering_rules": {
                            "target_must_be_current_or_candidate": True,
                            "new_and_conflict_target_must_be_empty": True,
                            "evolve_and_supersede_require_complete_merged_content": True,
                            "duplicate_does_not_create_revision": True,
                            "identity_acl_and_scope_are_engineering_owned": True,
                            "raw_chat_is_not_available": True,
                        },
                        "payload": payload,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0.1,
        "response_format": strict_response_format(
            "design_canonical_decision_v1",
            central_design_canonical_response_schema(payload),
        ),
        "max_completion_tokens": completion_limit,
    }
    body = prepare_structured_chat_body(config.endpoint, body)
    req = request.Request(
        chat_completions_url(config.endpoint.rstrip("/")),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        },
        method="POST",
    )
    started = time.monotonic()
    try:
        with request.urlopen(req, timeout=request_timeout) as resp:
            data = read_json_response(
                resp,
                timeout_seconds=request_timeout,
                started_monotonic=started,
            )
        return structured_output_from_chat_completion(data, request_body=body)
    except StructuredOutputError as exc:
        raise CentralStewardLLMInvalidResponse(str(exc)) from exc
    except Exception as exc:
        raise CentralStewardLLMUnavailable(
            f"design_canonical_failed:{_provider_failure_diagnostic(exc, started)}"
        ) from exc


def central_user_knowledge_messages(
    payload: dict[str, Any],
) -> list[dict[str, str]]:
    """Build the exact provider input for User canonical maintenance."""

    return [
        {
            "role": "system",
            "content": (
                "你是 shared-context 的 User Knowledge Canonical Steward。工程层已经完成同 owner ACL "
                "隔离、候选上限、exact revision 读取和敏感信息收窄。你负责独立审核复用价值并维护专业工作"
                "知识卡的语义连续性：判断新义、演进、重复、冲突或 owner 明确修正，并在创建 revision 时"
                "输出完整 canonical Markdown 和完整 canonical_projection。不能加入候选列表外的 ID，不能改变 owner、ACL、governed "
                "scope、card type、confirmation state 或 canonical identity。不能生成性格、心理、能力排名、"
                "生活画像、模仿口吻或替用户发言。只有 content_complete=true 的候选才能用于 "
                "evolve/supersede；合并必须保留现有卡和提案中仍有效且不冲突的内容，不能安全合并就输出 "
                "conflict。duplicate 只绑定既有候选，不创建正文。new_sense 表示与相似候选同名不同义。"
                "复核个人归属。仅由项目强制规定的做法，或去掉用户后只剩通用教程，输出 reclassify，"
                "route_classification 分别为 project_or_route_knowledge 或 generic_knowledge，不发布 Handbook。"
                "可被其他人学会是方法的价值。即使问题很常见，本人明确采用的独特阈值、顺序、"
                "取舍、授权边界或例外在另一任务里仍会改变行动时，应保留这些差异。"
                "person_knowledge 必须有真实同事问题、人物差异和行动增量。标题、摘要、transferable contexts"
                "表达跨项目人物知识；项目名、Route 名只放 origin_examples。Lexicon 不是技术名词纠错表，"
                "应包含跨语境含义和行动翻译；Method 必须保留步骤、分支、质量门、失败和停止条件。"
                "先独立填写 reuse_review。alternate_task 给出换掉原模块和交付物后的另一类任务，"
                "changed_action 说明同事因此改变的具体行动，boundary 指出有依据的适用限制。"
                "另一任务是假设测试，不能当作既往证据。evidence_count 仅表示材料数量。"
                "临时指令、这次配置、单次同意或单个文件的排版要求无法证明长期偏好。"
                "无依据时选择 reclassify，审核字段允许为空。对通过的卡片，先用触发条件和行动重写"
                "标题、摘要和正文，不保留原话。与已有卡的判断、行动和边界相同时优先归并。"
                "除 reclassify 外都须填写完整投影，包括重复卡。person_specific_delta 至少八个字，"
                "future_use_questions 和 transferable_application_contexts 至少各有一个非空条目。"
                "不要输出推理过程，严格输出 JSON。"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "task": USER_KNOWLEDGE_CANONICAL_CONTRACT,
                    "output_schema_enforced_by_provider": True,
                    "engineering_rules": {
                        "candidate_id_must_come_from_input": True,
                        "new_and_new_sense_candidate_must_be_empty": True,
                        "duplicate_requires_candidate_and_empty_content": True,
                        "conflict_requires_review_candidate": True,
                        "evolve_and_supersede_require_complete_target": True,
                        "evolve_and_supersede_require_complete_merged_content": True,
                        "identity_acl_scope_and_confirmation_are_engineering_owned": True,
                        "reclassify_requires_non_person_route_classification": True,
                        "person_decisions_require_person_specific_delta_and_real_questions": True,
                        "raw_chat_and_component_content_are_not_available": True,
                    },
                    "payload": payload,
                },
                ensure_ascii=False,
            ),
        },
    ]


def reviewed_user_decision(result: dict[str, Any]) -> dict[str, Any]:
    decision = dict(result)
    review = decision.pop("reuse_review", {})
    if decision.get("decision") != "reclassify":
        if not isinstance(review, dict) or not all(
            isinstance(review.get(field), str) and review[field].strip()
            for field in ("alternate_task", "changed_action", "boundary")
        ):
            raise CentralStewardLLMInvalidResponse("user_reuse_review_incomplete")
        projection = decision.get("canonical_projection", {})
        if not any(str(value).strip() for value in projection.get("transferable_application_contexts", [])):
            raise CentralStewardLLMInvalidResponse("user_reuse_context_missing")
    return decision


def central_user_knowledge_json(
    payload: dict[str, Any],
    timeout: float | None = None,
    *,
    max_completion_tokens: int = DEFAULT_USER_KNOWLEDGE_MAX_COMPLETION_TOKENS,
) -> dict[str, Any]:
    """Make one User canonical decision after engineering ACL isolation."""

    config = load_llm_config()
    require_llm_configuration(config)
    completion_limit = int(max_completion_tokens)
    if completion_limit <= 0:
        raise ValueError("user_knowledge_completion_token_limit_required")
    request_timeout = (
        timeout
        if timeout is not None
        else central_llm_timeout_seconds(DEFAULT_CANONICAL_LLM_TIMEOUT_SECONDS)
    )
    body = {
        "model": config.model,
        "messages": central_user_knowledge_messages(payload),
        "temperature": 0.1,
        "response_format": strict_response_format(
            USER_KNOWLEDGE_CANONICAL_CONTRACT,
            central_user_knowledge_response_schema(payload),
        ),
        "max_completion_tokens": completion_limit,
    }
    body = prepare_structured_chat_body(config.endpoint, body)
    req = request.Request(
        chat_completions_url(config.endpoint.rstrip("/")),
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.api_key}",
        },
        method="POST",
    )
    started = time.monotonic()
    try:
        with request.urlopen(req, timeout=request_timeout) as resp:
            data = read_json_response(
                resp,
                timeout_seconds=request_timeout,
                started_monotonic=started,
            )
        result = structured_output_from_chat_completion(data, request_body=body)
    except StructuredOutputError as exc:
        raise CentralStewardLLMInvalidResponse(str(exc)) from exc
    except Exception as exc:
        raise CentralStewardLLMUnavailable(
            "user_knowledge_canonical_failed:"
            f"{_provider_failure_diagnostic(exc, started)}"
        ) from exc
    return reviewed_user_decision(result)


def central_user_knowledge_input_upper_bound(
    payload: dict[str, Any],
) -> int:
    """Conservative budget units from the exact User dispatch messages."""

    return max(
        1,
        len(
            json.dumps(
                prepare_structured_chat_body(
                    load_llm_config().endpoint,
                    {
                        "messages": central_user_knowledge_messages(payload),
                        "response_format": strict_response_format(
                            USER_KNOWLEDGE_CANONICAL_CONTRACT,
                            central_user_knowledge_response_schema(payload),
                        ),
                    },
                ),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ),
    )
