from __future__ import annotations

import json
import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib import request
from urllib.error import HTTPError, URLError

from ..contracts.llm_transport import (
    CODEMAKER_HUB_DEFAULT_ENDPOINT,
    CODEMAKER_HUB_DEFAULT_MODEL,
    compact_json,
    compose_cached_system_prompt,
    http_llm_headers,
    int_env,
    invoke_codex_cli_structured_json,
    maybe_attach_prompt_cache_key,
    request_structured_json,
    resolve_plugin_model,
)
from ..contracts.structured_outputs import (
    StructuredOutputError,
    LLM_API_PROTOCOLS,
    array_schema,
    prepare_structured_body,
    strict_object,
    strict_response_format,
    string_array_schema,
    string_schema,
    structured_api_url,
    structured_chat_completions_url,
    structured_output_mode,
)
from ..contracts.utils import text_summary
from ..member_settings import CLI_MODEL, managed_plugin_values
from .llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    active_llm_timeout,
    charge_active_llm_call,
    llm_provider_slot,
)

CLIENT_EXTRACTION_SCHEMA_VERSION = "client_extraction.v1"
CLIENT_EXTRACTION_PROMPT_REVISION = "local_context_asset_enrichment.prompt.v3"


class PluginLLMError(RuntimeError):
    """插件侧 LLM 不可用或返回不可用结果。"""


@dataclass
class PluginLLMConfig:
    endpoint: str
    model: str
    api_key_env: str = "SHARED_CONTEXT_PLUGIN_LLM_API_KEY"
    enabled: str = "auto"
    timeout_seconds: float = 8.0
    api_protocol: str = "chat_completions"
    fast_model: str = ""
    deep_model: str = ""

    def model_for(self, tier: str) -> str:
        if self.api_protocol == "codex_cli":
            return self.model
        return resolve_plugin_model(self.model, tier=tier, env={
            "SHARED_CONTEXT_PLUGIN_LLM_FAST_MODEL": self.fast_model,
            "SHARED_CONTEXT_USER_DISTILLATION_DEEP_MODEL": self.deep_model,
        })

    @property
    def api_key(self) -> str:
        if self.api_protocol in {"codex_cli", "codemaker_hub"}:
            return ""
        values = managed_plugin_values()
        return values.get(
            self.api_key_env, os.environ.get(self.api_key_env, "")
        ).strip()

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key)

    @property
    def should_try(self) -> bool:
        if self.api_protocol not in LLM_API_PROTOCOLS:
            return False
        value = (self.enabled or "auto").strip().lower()
        if value in {"0", "false", "off", "no", "disabled"}:
            return False
        if self.api_protocol == "codex_cli":
            return True
        if not self.endpoint or not self.model:
            return False
        if self.api_protocol == "codemaker_hub":
            return True
        if value in {"1", "true", "on", "yes", "enabled", "auto"}:
            return self.has_api_key
        return self.has_api_key


@dataclass
class LocalExtractionHints:
    summary: str
    tags: list[str] = field(default_factory=list)
    intents: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)
    project_context_role: str = ""
    project_binding_evidence: list[str] = field(default_factory=list)
    status: str = "deterministic_fallback"
    source: str = "deterministic"
    reason: str = ""

    def metadata(self) -> dict[str, Any]:
        return {
            "schema_version": CLIENT_EXTRACTION_SCHEMA_VERSION,
            "status": self.status,
            "source": self.source,
            "project_context_role": self.project_context_role,
            "project_binding_evidence": self.project_binding_evidence,
            "reason": self.reason,
            "summary_is_local_preprocessed": True,
            "does_not_change_permissions": True,
            "does_not_decide_publish": True,
        }

    def cache_payload(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "tags": list(self.tags),
            "intents": list(self.intents),
            "examples": list(self.examples),
            "project_context_role": self.project_context_role,
            "project_binding_evidence": list(self.project_binding_evidence),
            "status": self.status,
            "source": self.source,
            "reason": self.reason,
        }

    @classmethod
    def from_cache_payload(cls, value: dict[str, Any]) -> "LocalExtractionHints":
        if not isinstance(value, dict) or not str(value.get("summary", "")):
            raise ValueError("local_extraction_hint_cache_invalid")
        return cls(
            summary=str(value["summary"]),
            tags=string_list(value.get("tags")),
            intents=string_list(value.get("intents")),
            examples=string_list(value.get("examples")),
            project_context_role=str(value.get("project_context_role", "")),
            project_binding_evidence=string_list(
                value.get("project_binding_evidence")
            ),
            status=str(value.get("status", "deterministic_fallback")),
            source=str(value.get("source", "deterministic")),
            reason=str(value.get("reason", "")),
        )


def load_plugin_llm_config() -> PluginLLMConfig:
    load_env_file()
    values = {**os.environ, **managed_plugin_values()}
    protocol = values.get("SHARED_CONTEXT_PLUGIN_LLM_API_PROTOCOL", "chat_completions").strip()
    if protocol == "codex_cli":
        return PluginLLMConfig(
            endpoint="", model=values.get(CLI_MODEL, "").strip(), api_protocol=protocol,
            enabled=values.get("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "auto"),
            timeout_seconds=120.0,
        )
    if protocol == "codemaker_hub":
        timeout = parse_float(values.get("SHARED_CONTEXT_PLUGIN_LLM_TIMEOUT_SECONDS"), 30.0)
        return PluginLLMConfig(
            endpoint=values.get("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT", "").strip() or CODEMAKER_HUB_DEFAULT_ENDPOINT,
            model=values.get("SHARED_CONTEXT_PLUGIN_LLM_MODEL", "").strip() or CODEMAKER_HUB_DEFAULT_MODEL,
            api_key_env=values.get(
                "SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV",
                "SHARED_CONTEXT_PLUGIN_LLM_API_KEY",
            ),
            enabled=values.get("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "auto"),
            timeout_seconds=timeout,
            api_protocol=protocol,
            fast_model=values.get("SHARED_CONTEXT_PLUGIN_LLM_FAST_MODEL", "").strip(),
            deep_model=values.get("SHARED_CONTEXT_USER_DISTILLATION_DEEP_MODEL", "").strip(),
        )
    timeout = parse_float(values.get("SHARED_CONTEXT_PLUGIN_LLM_TIMEOUT_SECONDS"), 8.0)
    return PluginLLMConfig(
        endpoint=values.get("SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT", "").strip(),
        model=values.get("SHARED_CONTEXT_PLUGIN_LLM_MODEL", "").strip(),
        api_key_env=values.get(
            "SHARED_CONTEXT_PLUGIN_LLM_API_KEY_ENV",
            "SHARED_CONTEXT_PLUGIN_LLM_API_KEY",
        ),
        enabled=values.get("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "auto"),
        timeout_seconds=timeout,
        api_protocol=protocol,
        fast_model=values.get("SHARED_CONTEXT_PLUGIN_LLM_FAST_MODEL", "").strip(),
        deep_model=values.get("SHARED_CONTEXT_USER_DISTILLATION_DEEP_MODEL", "").strip(),
    )


def plugin_llm_doctor(check_connection: bool = False) -> dict[str, Any]:
    config = load_plugin_llm_config()
    if config.api_protocol not in LLM_API_PROTOCOLS:
        status = "invalid_configuration"
    elif config.should_try:
        status = "ready"
    elif config.api_protocol == "codex_cli":
        status = "disabled"
    elif config.api_protocol == "codemaker_hub":
        status = "missing_configuration" if (not config.endpoint or not config.model) else "disabled"
    elif not config.has_api_key:
        status = "missing_api_key"
    elif not config.endpoint or not config.model:
        status = "missing_configuration"
    else:
        status = "disabled"
    payload: dict[str, Any] = {
        "required": False,
        "required_for": {"project_context_enrichment": False, "design_evolution_governance": True},
        "status": status,
        "endpoint_configured": bool(config.endpoint),
        "endpoint": config.endpoint,
        "chat_completions_url": (
            structured_api_url(config.endpoint, config.api_protocol)
            if config.endpoint and config.api_protocol in {"chat_completions", "codemaker_hub"} else ""
        ),
        "api_protocol": config.api_protocol,
        "request_url": (
            structured_api_url(config.endpoint, config.api_protocol)
            if config.api_protocol == "codex_cli" or (config.endpoint and config.api_protocol in LLM_API_PROTOCOLS) else ""
        ),
        "model": config.model,
        "api_key_env": config.api_key_env,
        "api_key_present": config.has_api_key,
        "direct_key_env": "SHARED_CONTEXT_PLUGIN_LLM_API_KEY",
        "enabled": config.enabled,
        "role": "client_side_extraction_and_design_governance",
        "structured_outputs": (
            "codex_cli_output_schema" if config.api_protocol == "codex_cli"
            else "json_object_schema_validated" if config.api_protocol == "codemaker_hub"
            else "responses_json_schema_strict_required" if config.api_protocol == "responses"
            else structured_output_mode(config.endpoint)
        ),
        "capabilities": [
            "local_summary",
            "tags_intents",
            "examples",
            "project_context_role_hint",
            "project_binding_evidence",
            "persistent_design_object_admission",
            "design_value_gate",
            "governed_object_binding_gate",
            "bound_design_note_maintenance",
            "multi_topic_design_governance",
        ],
        "note": "插件侧 LLM 只处理本机授权材料；先做持久设计对象准入，再为已绑定对象维护 Note。它不决定权限、发布、公共项目或中央服 ACL。",
    }
    if check_connection and config.should_try:
        try:
            started = time.monotonic()
            result = plugin_extraction_json(
                "doctor_ping",
                {
                    "title": "插件侧 LLM 连通性测试",
                    "resource_type": "project_rule",
                    "source_display": "diagnostic",
                    "text_excerpt": "用于检查客户端抽取 LLM 是否能返回 JSON。",
                },
                timeout=config.timeout_seconds,
            )
            payload["connection"] = {
                "status": "ok",
                "latency_ms": round((time.monotonic() - started) * 1000),
                "structured_outputs_strict": True,
                "response_keys": sorted(result.keys()),
            }
        except PluginLLMError as exc:
            payload["status"] = "unreachable"
            payload["connection"] = {"status": "failed", "reason": str(exc)}
    elif check_connection:
        payload["connection"] = {"status": "skipped", "reason": status}
    return payload


def build_local_extraction_hints(
    *,
    title: str,
    text: str,
    resource_type: str,
    source_display: str,
    deterministic_tags: list[str],
    deterministic_intents: list[str],
    allow_llm: bool = True,
    llm_skip_reason: str = "",
    llm_timeout_seconds: float | None = None,
) -> LocalExtractionHints:
    existing_description = extract_existing_description(text)
    role = project_context_role_for(resource_type)
    if existing_description:
        return LocalExtractionHints(
            summary=existing_description,
            tags=dedupe([*deterministic_tags, role_tag(role)]),
            intents=dedupe(deterministic_intents),
            examples=[],
            project_context_role=role,
            project_binding_evidence=deterministic_evidence(resource_type, source_display),
            status="existing_description_applied",
            source="local_declared_description",
            reason="resource_declares_description",
        )

    fallback = LocalExtractionHints(
        summary=text_summary(text),
        tags=dedupe([*deterministic_tags, role_tag(role)]),
        intents=dedupe(deterministic_intents),
        examples=[],
        project_context_role=role,
        project_binding_evidence=deterministic_evidence(resource_type, source_display),
        status="deterministic_fallback",
        source="deterministic",
        reason="plugin_llm_not_attempted",
    )
    config = load_plugin_llm_config()
    if not allow_llm:
        fallback.status = "plugin_llm_backoff_fallback"
        fallback.reason = llm_skip_reason or "plugin_llm_retry_backoff"
        return fallback
    if not config.should_try:
        fallback.status = "plugin_llm_unavailable_fallback"
        fallback.reason = "plugin_llm_disabled_or_missing_api_key"
        return fallback

    try:
        raw = plugin_extraction_json(
            "local_context_asset_enrichment",
            {
                "schema_version": CLIENT_EXTRACTION_SCHEMA_VERSION,
                "title": title,
                "resource_type": resource_type,
                "source_display": source_display,
                "deterministic": {
                    "summary": fallback.summary,
                    "tags": deterministic_tags,
                    "intents": deterministic_intents,
                    "project_context_role": role,
                    "project_binding_evidence": fallback.project_binding_evidence,
                },
                "text_excerpt": text[:6000],
            },
            timeout=(
                min(config.timeout_seconds, llm_timeout_seconds)
                if llm_timeout_seconds is not None
                else config.timeout_seconds
            ),
        )
        return merge_llm_hints(raw, fallback)
    except PluginLLMError as exc:
        fallback.status = "plugin_llm_failed_fallback"
        fallback.reason = f"{type(exc).__name__}:{exc}"
        return fallback


_CLIENT_EXTRACTION_SYSTEM_PROMPT = (
    "你是 shared-context 的客户端抽取 LLM。"
    "你只能处理本机已经授权读取的当前材料，不能决定权限、发布、公共项目或中央服视图。"
    "你的任务是为本机 manifest 生成轻量 summary、tags、intents、examples、project_context_role 和证据。"
    "如果材料已经有清晰 description，应保持其含义，不要扩写成营销文案。"
    "不要输出正文摘抄，不要暴露密钥、token、绝对路径或未授权信息。"
    "必须只输出严格 JSON。"
)
_CLIENT_EXTRACTION_RULES = {
    "summary": "一句话说明它能帮 Agent 做什么；不要声称已上传或已共享。",
    "tags": (
        "3-8 个可直接用于搜索召回的稳定领域词、对象名或常用别名；"
        "优先复用 deterministic.tags，禁止工作、任务、文件、项目等泛词。"
    ),
    "intents": (
        "1-5 个可直接匹配用户搜索的‘动作 + 对象’短任务意图；"
        "优先复用 deterministic.intents，不写完整说明句、背景句或功能词。"
    ),
    "examples": "0-3 个短使用场景。",
    "project_context_role": "只能基于本材料判断；证据不足用 uncertain_project_context。",
    "project_binding_evidence": "列出 1-5 条短证据，不复制长正文。",
}
_CLIENT_EXTRACTION_BATCH_SYSTEM_PROMPT = (
    _CLIENT_EXTRACTION_SYSTEM_PROMPT
    + "批量模式：对 items 中每个 item_id 恰好返回一条结果，不得新增或遗漏 item_id。"
)


def route1_llm_batch_size() -> int:
    return int_env(
        "SHARED_CONTEXT_ROUTE1_LLM_BATCH_SIZE",
        default=6,
        minimum=1,
        maximum=16,
    )


def build_local_extraction_hints_batch(
    items: list[dict[str, Any]],
    *,
    allow_llm: bool = True,
    llm_skip_reason: str = "",
    llm_timeout_seconds: float | None = None,
) -> list[LocalExtractionHints]:
    """Enrich multiple Route 1 files in one structured LLM call when possible."""

    if not items:
        return []
    if len(items) == 1:
        item = items[0]
        return [
            build_local_extraction_hints(
                title=str(item["title"]),
                text=str(item["text"]),
                resource_type=str(item["resource_type"]),
                source_display=str(item["source_display"]),
                deterministic_tags=list(item["deterministic_tags"]),
                deterministic_intents=list(item["deterministic_intents"]),
                allow_llm=allow_llm,
                llm_skip_reason=llm_skip_reason,
                llm_timeout_seconds=llm_timeout_seconds,
            )
        ]

    fallbacks: list[LocalExtractionHints] = []
    llm_indices: list[int] = []
    batch_payload_items: list[dict[str, Any]] = []
    config = load_plugin_llm_config()
    for idx, item in enumerate(items):
        text = str(item["text"])
        resource_type = str(item["resource_type"])
        source_display = str(item["source_display"])
        deterministic_tags = list(item["deterministic_tags"])
        deterministic_intents = list(item["deterministic_intents"])
        role = project_context_role_for(resource_type)
        existing_description = extract_existing_description(text)
        if existing_description:
            fallbacks.append(
                LocalExtractionHints(
                    summary=existing_description,
                    tags=dedupe([*deterministic_tags, role_tag(role)]),
                    intents=dedupe(deterministic_intents),
                    examples=[],
                    project_context_role=role,
                    project_binding_evidence=deterministic_evidence(
                        resource_type,
                        source_display,
                    ),
                    status="existing_description_applied",
                    source="local_declared_description",
                    reason="resource_declares_description",
                )
            )
            continue
        fallback = LocalExtractionHints(
            summary=text_summary(text),
            tags=dedupe([*deterministic_tags, role_tag(role)]),
            intents=dedupe(deterministic_intents),
            examples=[],
            project_context_role=role,
            project_binding_evidence=deterministic_evidence(
                resource_type,
                source_display,
            ),
            status="deterministic_fallback",
            source="deterministic",
            reason="plugin_llm_not_attempted",
        )
        if not allow_llm:
            fallback.status = "plugin_llm_backoff_fallback"
            fallback.reason = llm_skip_reason or "plugin_llm_retry_backoff"
            fallbacks.append(fallback)
            continue
        if not config.should_try:
            fallback.status = "plugin_llm_unavailable_fallback"
            fallback.reason = "plugin_llm_disabled_or_missing_api_key"
            fallbacks.append(fallback)
            continue
        fallbacks.append(fallback)
        llm_indices.append(idx)
        batch_payload_items.append(
            {
                "item_id": f"item_{idx}",
                "title": str(item["title"]),
                "resource_type": resource_type,
                "source_display": source_display,
                "deterministic": {
                    "summary": fallback.summary,
                    "tags": deterministic_tags,
                    "intents": deterministic_intents,
                    "project_context_role": role,
                    "project_binding_evidence": fallback.project_binding_evidence,
                },
                "text_excerpt": text[:3200],
            }
        )

    if not llm_indices:
        return fallbacks
    if len(llm_indices) == 1:
        only_idx = llm_indices[0]
        item = items[only_idx]
        fallbacks[only_idx] = build_local_extraction_hints(
            title=str(item["title"]),
            text=str(item["text"]),
            resource_type=str(item["resource_type"]),
            source_display=str(item["source_display"]),
            deterministic_tags=list(item["deterministic_tags"]),
            deterministic_intents=list(item["deterministic_intents"]),
            allow_llm=allow_llm,
            llm_skip_reason=llm_skip_reason,
            llm_timeout_seconds=llm_timeout_seconds,
        )
        return fallbacks

    try:
        raw_batch = plugin_extraction_batch_json(
            batch_payload_items,
            timeout=(
                min(max(config.timeout_seconds, 20.0), llm_timeout_seconds)
                if llm_timeout_seconds is not None
                else max(config.timeout_seconds, 20.0)
            ),
        )
        raw_results = raw_batch.get("results")
        if not isinstance(raw_results, list):
            raise PluginLLMError("batch_extraction_results_required")
        by_id = {
            str(entry.get("item_id", "")): entry
            for entry in raw_results
            if isinstance(entry, dict) and entry.get("item_id")
        }
        for idx in llm_indices:
            entry = by_id.get(f"item_{idx}")
            if isinstance(entry, dict):
                fallbacks[idx] = merge_llm_hints(entry, fallbacks[idx])
            else:
                fallbacks[idx].status = "plugin_llm_failed_fallback"
                fallbacks[idx].reason = "PluginLLMError:batch_item_missing"
        return fallbacks
    except PluginLLMError as exc:
        err_lower = str(exc).lower()
        is_budget_or_timeout = any(
            marker in err_lower
            for marker in ("timeout", "timed out", "deadline", "quota", "start_window")
        )
        can_split = (
            len(llm_indices) > 2
            and not is_budget_or_timeout
            and (llm_timeout_seconds is None or llm_timeout_seconds >= 12.0)
            and "HTTPError:401" not in str(exc)
            and "HTTPError:403" not in str(exc)
        )
        if can_split:
            mid = len(items) // 2
            left = build_local_extraction_hints_batch(
                items[:mid],
                allow_llm=allow_llm,
                llm_skip_reason=llm_skip_reason,
                llm_timeout_seconds=llm_timeout_seconds,
            )
            right = build_local_extraction_hints_batch(
                items[mid:],
                allow_llm=allow_llm,
                llm_skip_reason=llm_skip_reason,
                llm_timeout_seconds=llm_timeout_seconds,
            )
            return [*left, *right]
        for idx in llm_indices:
            fallbacks[idx].status = "plugin_llm_failed_fallback"
            fallbacks[idx].reason = f"{type(exc).__name__}:{exc}"
        return fallbacks


def plugin_extraction_batch_json(
    items: list[dict[str, Any]],
    timeout: float | None = None,
) -> dict[str, Any]:
    config = load_plugin_llm_config()
    if config.api_protocol != "codex_cli":
        if config.api_protocol != "codemaker_hub" and not config.has_api_key:
            raise PluginLLMError(f"api_key_missing:{config.api_key_env}")
        if not config.endpoint or not config.model:
            raise PluginLLMError("plugin_llm_endpoint_or_model_missing")
    configured_timeout = timeout or max(config.timeout_seconds, 20.0)
    model = config.model_for("fast")
    task = "local_context_asset_enrichment_batch"
    schema = local_extraction_batch_response_schema()
    system_prompt = compose_cached_system_prompt(
        _CLIENT_EXTRACTION_BATCH_SYSTEM_PROMPT,
        _CLIENT_EXTRACTION_RULES,
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": compact_json(
                {
                    "task": task,
                    "schema_version": CLIENT_EXTRACTION_SCHEMA_VERSION,
                    "prompt_revision": CLIENT_EXTRACTION_PROMPT_REVISION,
                    "output_schema_enforced_by_provider": True,
                    "items": items,
                }
            ),
        },
    ]
    operation_id = hashlib.sha256(
        "\n".join(str(item.get("source_display", "")) for item in items).encode("utf-8")
    ).hexdigest()[:24]

    if config.api_protocol == "codex_cli":
        try:
            with llm_provider_slot(configured_timeout + 1.0):
                charge_active_llm_call(task, operation_id)
                request_timeout = active_llm_timeout(configured_timeout)
                return invoke_codex_cli_structured_json(
                    task=task,
                    messages=messages,
                    schema=schema,
                    model=model,
                    timeout_seconds=request_timeout,
                    side="plugin",
                    tier="fast",
                )
        except (LLMQuotaExceeded, LLMDeadlineExceeded, LLMStartWindowInsufficient) as exc:
            raise PluginLLMError(str(exc)) from exc
        except StructuredOutputError as exc:
            raise PluginLLMError(str(exc)) from exc
        except Exception as exc:
            raise PluginLLMError(f"llm_request_failed:{type(exc).__name__}") from exc

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "max_completion_tokens": min(4_000, 400 + 360 * len(items)),
        "response_format": strict_response_format(task, schema),
    }
    body = maybe_attach_prompt_cache_key(
        body,
        endpoint=config.endpoint,
        cache_key=f"plugin:{task}",
    )
    body = prepare_structured_body(config.endpoint, body, config.api_protocol)
    req = request.Request(
        structured_api_url(config.endpoint, config.api_protocol),
        data=compact_json(body).encode("utf-8"),
        headers=http_llm_headers(config.api_key),
        method="POST",
    )
    try:
        with llm_provider_slot(configured_timeout + 1.0):
            charge_active_llm_call(task, operation_id)
            request_timeout = active_llm_timeout(configured_timeout)
            return request_structured_json(
                req, body, request_timeout, task=task, tier="fast", model=model, transport=config.api_protocol,
                expected_schema=schema if config.api_protocol == "codemaker_hub" else None,
            )
    except (
        LLMQuotaExceeded,
        LLMDeadlineExceeded,
        LLMStartWindowInsufficient,
    ) as exc:
        raise PluginLLMError(str(exc)) from exc
    except HTTPError as exc:
        raise PluginLLMError(f"llm_request_failed:HTTPError:{exc.code}") from exc
    except URLError as exc:
        reason = (
            type(exc.reason).__name__
            if getattr(exc, "reason", None) is not None
            else "unknown"
        )
        raise PluginLLMError(f"llm_request_failed:URLError:{reason}") from exc
    except StructuredOutputError as exc:
        raise PluginLLMError(str(exc)) from exc
    except Exception as exc:
        raise PluginLLMError(f"llm_request_failed:{type(exc).__name__}") from exc


def plugin_extraction_json(task: str, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
    config = load_plugin_llm_config()
    if config.api_protocol != "codex_cli":
        if config.api_protocol != "codemaker_hub" and not config.has_api_key:
            raise PluginLLMError(f"api_key_missing:{config.api_key_env}")
        if not config.endpoint or not config.model:
            raise PluginLLMError("plugin_llm_endpoint_or_model_missing")
    configured_timeout = timeout or config.timeout_seconds
    model = config.model_for("fast")
    schema = local_extraction_response_schema()
    system_prompt = compose_cached_system_prompt(
        _CLIENT_EXTRACTION_SYSTEM_PROMPT,
        _CLIENT_EXTRACTION_RULES,
    )
    messages = [
        {
            "role": "system",
            "content": system_prompt,
        },
        {
            "role": "user",
            "content": compact_json(
                {
                    "task": task,
                    "schema_version": CLIENT_EXTRACTION_SCHEMA_VERSION,
                    "prompt_revision": CLIENT_EXTRACTION_PROMPT_REVISION,
                    "output_schema_enforced_by_provider": True,
                    "payload": payload,
                }
            ),
        },
    ]

    if config.api_protocol == "codex_cli":
        try:
            with llm_provider_slot(configured_timeout + 1.0):
                charge_active_llm_call(
                    task,
                    str(payload.get("operation_id", "")),
                )
                request_timeout = active_llm_timeout(configured_timeout)
                return invoke_codex_cli_structured_json(
                    task=task,
                    messages=messages,
                    schema=schema,
                    model=model,
                    timeout_seconds=request_timeout,
                    side="plugin",
                    tier="fast",
                )
        except (
            LLMQuotaExceeded,
            LLMDeadlineExceeded,
            LLMStartWindowInsufficient,
        ) as exc:
            raise PluginLLMError(str(exc)) from exc
        except StructuredOutputError as exc:
            raise PluginLLMError(str(exc)) from exc
        except Exception as exc:
            raise PluginLLMError(f"llm_request_failed:{type(exc).__name__}") from exc

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "max_completion_tokens": 1200,
        "response_format": strict_response_format(
            "local_context_asset_enrichment",
            schema,
        ),
    }
    body = maybe_attach_prompt_cache_key(
        body,
        endpoint=config.endpoint,
        cache_key=f"plugin:{task}",
    )
    body = prepare_structured_body(config.endpoint, body, config.api_protocol)
    req = request.Request(
        structured_api_url(config.endpoint, config.api_protocol),
        data=compact_json(body).encode("utf-8"),
        headers=http_llm_headers(config.api_key),
        method="POST",
    )
    try:
        with llm_provider_slot(configured_timeout + 1.0):
            charge_active_llm_call(
                task,
                str(payload.get("operation_id", "")),
            )
            request_timeout = active_llm_timeout(configured_timeout)
            return request_structured_json(
                req, body, request_timeout, task=task, tier="fast", model=model, transport=config.api_protocol,
                expected_schema=schema if config.api_protocol == "codemaker_hub" else None,
            )
    except (
        LLMQuotaExceeded,
        LLMDeadlineExceeded,
        LLMStartWindowInsufficient,
    ) as exc:
        raise PluginLLMError(str(exc)) from exc
    except HTTPError as exc:
        raise PluginLLMError(f"llm_request_failed:HTTPError:{exc.code}") from exc
    except URLError as exc:
        reason = (
            type(exc.reason).__name__
            if getattr(exc, "reason", None) is not None
            else "unknown"
        )
        raise PluginLLMError(f"llm_request_failed:URLError:{reason}") from exc
    except StructuredOutputError as exc:
        raise PluginLLMError(str(exc)) from exc
    except Exception as exc:
        raise PluginLLMError(f"llm_request_failed:{type(exc).__name__}") from exc


def local_extraction_batch_response_schema() -> dict[str, Any]:
    item_props = dict(local_extraction_response_schema()["properties"])
    return strict_object(
        {
            "results": array_schema(
                strict_object({"item_id": string_schema(), **item_props})
            )
        }
    )


def local_extraction_response_schema() -> dict[str, Any]:
    return strict_object(
        {
            "summary": string_schema(),
            "tags": string_array_schema(),
            "intents": string_array_schema(),
            "examples": string_array_schema(),
            "project_context_role": string_schema(
                enum=[
                    "project_rule",
                    "project_skill",
                    "project_workflow",
                    "project_agent_asset",
                    "project_tooling",
                    "project_identity_hint",
                    "project_specific_adaptation",
                    "project_reference_to_personal_capability",
                    "uncertain_project_context",
                ]
            ),
            "project_binding_evidence": string_array_schema(),
        }
    )


def local_extraction_contract_id(*, excerpt_limit: int = 6000) -> str:
    """Digest of every input that can intentionally change cached hints."""

    config = load_plugin_llm_config()
    payload = {
        "schema_version": CLIENT_EXTRACTION_SCHEMA_VERSION,
        "prompt_revision": CLIENT_EXTRACTION_PROMPT_REVISION,
        "model": config.model_for("fast"),
        "api_protocol": config.api_protocol,
        "endpoint": config.endpoint.rstrip("/"),
        "provider_enabled": config.should_try,
        "excerpt_limit": max(1, min(6000, int(excerpt_limit))),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def merge_llm_hints(raw: dict[str, Any], fallback: LocalExtractionHints) -> LocalExtractionHints:
    summary = clean_string(raw.get("summary")) or fallback.summary
    role = clean_string(raw.get("project_context_role")) or fallback.project_context_role
    if role not in valid_project_context_roles():
        role = fallback.project_context_role or "uncertain_project_context"
    return LocalExtractionHints(
        summary=summary[:600],
        tags=dedupe([*fallback.tags, *string_list(raw.get("tags"))], limit=12),
        intents=dedupe([*fallback.intents, *string_list(raw.get("intents"))], limit=8),
        examples=dedupe(string_list(raw.get("examples")), limit=3),
        project_context_role=role,
        project_binding_evidence=dedupe(
            [*fallback.project_binding_evidence, *string_list(raw.get("project_binding_evidence"))],
            limit=8,
        ),
        status="plugin_llm_applied",
        source="plugin_llm",
        reason="client_side_llm_enriched_manifest",
    )


def extract_existing_description(text: str) -> str:
    lines = text.splitlines()
    in_frontmatter = bool(lines and lines[0].strip() == "---")
    for index, line in enumerate(lines[:80]):
        stripped = line.strip()
        if index > 0 and in_frontmatter and stripped == "---":
            break
        match = re.match(r"(?i)^description\s*:\s*(.+)$", stripped)
        if match:
            return clean_string(match.group(1).strip().strip('"').strip("'"))[:600]
    return ""


def project_context_role_for(resource_type: str) -> str:
    value = resource_type.lower()
    if "rule" in value:
        return "project_rule"
    if "skill" in value:
        return "project_skill"
    if "workflow" in value:
        return "project_workflow"
    if "agent" in value or "command" in value:
        return "project_agent_asset"
    if "tool" in value:
        return "project_tooling"
    return "uncertain_project_context"


def role_tag(role: str) -> str:
    return role.replace("_", "-") if role else ""


def deterministic_evidence(resource_type: str, source_display: str) -> list[str]:
    evidence = [f"resource_type:{resource_type}"]
    if source_display:
        evidence.append(f"path:{source_display}")
    return evidence


def valid_project_context_roles() -> set[str]:
    return {
        "project_rule",
        "project_skill",
        "project_workflow",
        "project_agent_asset",
        "project_tooling",
        "project_identity_hint",
        "project_specific_adaptation",
        "project_reference_to_personal_capability",
        "uncertain_project_context",
    }


def chat_completions_url(endpoint: str) -> str:
    return structured_chat_completions_url(endpoint)


def load_env_file() -> None:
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


def clean_string(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().split())


def string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [clean_string(item) for item in value if clean_string(item)]
    return []


def dedupe(values: list[str], limit: int = 12) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = clean_string(value)
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned[:80])
        if len(result) >= limit:
            break
    return result


def parse_float(value: str | None, default: float) -> float:
    try:
        return float(value) if value is not None else default
    except ValueError:
        return default
