from __future__ import annotations

from collections import OrderedDict
import json
import re
import threading
import time
from typing import Any, Callable, Mapping, Sequence
from urllib import request
from urllib.error import HTTPError, URLError

from ..contracts.llm_transport import (
    codex_cli_failure_code,
    compact_json,
    compose_cached_system_prompt,
    http_llm_headers,
    invoke_codex_cli_structured_json,
    is_truthy_env,
    maybe_attach_prompt_cache_key,
    request_structured_json,
)
from ..contracts.structured_outputs import (
    StructuredOutputError,
    array_schema,
    prepare_structured_body,
    strict_object,
    strict_response_format,
    string_schema,
    structured_api_url,
)
from ..contracts.utils import sha256_text
from .llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    active_llm_timeout,
    assert_llm_start_window,
    charge_active_llm_call,
    llm_provider_slot,
)
from .plugin_llm import PluginLLMError, load_plugin_llm_config


UNIFIED_TRIAGE_TASK = "triage_multi_route_history_windows.v1"
UNIFIED_TRIAGE_ROUTES = (
    "design_thinking",
    "user_distillation",
    "public_project_work_progress",
)
UNIFIED_TRIAGE_BATCH_LIMIT = 16
_TRIVIAL_ACK_RE = re.compile(
    r"^(?:ok|okay|continue|next|thanks|thx|hi|hello|ping|"
    r"好的|好|行|可以|继续|收到|明白|谢谢|嗯|1|111|git\s+status|ls|pwd)[\s.!！。？?]*$",
    flags=re.IGNORECASE,
)

UNIFIED_TRIAGE_SYSTEM_PROMPT = (
    "你是 shared-context 的多路由历史窗口联合预筛器。"
    "输入是多个历史窗口的原生摘要、首尾消息、采样用户消息和 artifact hints，不是完整聊天。"
    "一次请求同时为每条已启用路由判断该窗口是否值得进入后续昂贵深化治理："
    "1) design_thinking：讨论产品主要能力、技术系统/框架/跨模块契约或整体美术体系的设计、取舍或演进；"
    "2) user_distillation：包含 owner 个人可跨项目复用的术语定义、判断框架、方法步骤、反复纠偏或协作约定；"
    "3) public_project_work_progress：讨论公共项目里程碑/工作包拆解、进展、依赖、阻塞或测试验收。"
    "每个路由返回 relevant / rejected / uncertain：明确无关才 rejected；预览不足但可能有关时 uncertain。"
    "不要复述原文，不要输出隐藏思维链，严格返回 JSON。"
)
UNIFIED_TRIAGE_RULES = {
    "closed_world": "每个输入窗口恰好返回一项，binding_id 和 preview_digest 原样返回。",
    "false_negative": "存在明确迹象时 relevant；预览不足但可能相关时 uncertain；确定无关才 rejected。",
    "route_separation": "纯当前项目方案归 design_thinking，不归 user_distillation；个人可迁移方法/术语/协作边界归 user_distillation。",
    "privacy": "不输出聊天原文、绝对路径、密钥或内部 locator。",
}


def triage_cheap_gate_enabled() -> bool:
    return is_truthy_env("SHARED_CONTEXT_TRIAGE_CHEAP_GATE", default=True)


def unified_history_triage_enabled() -> bool:
    return is_truthy_env("SHARED_CONTEXT_UNIFIED_HISTORY_TRIAGE", default=True)


def _preview_has_artifact_hints(preview: Mapping[str, Any]) -> bool:
    hints = preview.get("artifact_hints")
    if isinstance(hints, list) and any(hints):
        return True
    if isinstance(hints, Mapping) and any(hints.values()):
        return True
    return False


def _preview_has_native_summaries(preview: Mapping[str, Any]) -> bool:
    summaries = preview.get("native_summaries")
    if isinstance(summaries, list):
        return any(str(item or "").strip() for item in summaries)
    if isinstance(summaries, str):
        return bool(summaries.strip())
    return False


def _preview_user_texts(preview: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    for key in (
        "first_turns",
        "latest_turns",
        "owner_turn_candidates",
        "head_messages",
        "tail_messages",
        "sampled_owner_turns",
        "messages",
        "owner_messages",
    ):
        items = preview.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, Mapping):
                role = str(item.get("role", "user")).strip().casefold()
                if role in {"user", "owner", ""}:
                    text = str(item.get("text") or item.get("content") or item.get("excerpt") or "").strip()
                    if text:
                        texts.append(text)
            elif isinstance(item, str) and item.strip():
                texts.append(item.strip())
    return texts


def classify_trivial_history_window(
    preview: Mapping[str, Any],
) -> tuple[bool, str]:
    """Deterministically reject empty/trivial noise windows before calling LLM."""

    if not isinstance(preview, Mapping) or not preview:
        return False, ""
    if _preview_has_artifact_hints(preview):
        return False, ""
    if _preview_has_native_summaries(preview):
        return False, ""
    if preview.get("role_counts_complete") is False:
        return False, ""
    counts = preview.get("role_counts", {})
    if not isinstance(counts, Mapping) or counts.get("user", 1) not in (1, 2):
        return False, ""
    if preview.get("eligible_message_count", preview.get("message_count", 0)) not in range(5):
        return False, ""
    if "first_turns" in preview and (
        not counts or any(not isinstance(count, int) for count in counts.values())
        or sum(counts.values()) > 4
    ):
        return False, ""
    user_texts = _preview_user_texts(preview)
    if user_texts and all(_TRIVIAL_ACK_RE.fullmatch(text) for text in user_texts):
        return True, "trivial_window_prefilter_ack_only"
    return False, ""


class UnifiedHistoryTriageCache:
    """Bounded thread-safe TTL cache sharing multi-route triage decisions."""

    def __init__(self, *, max_entries: int = 2048, ttl_seconds: float = 1800.0):
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str], tuple[float, dict[str, str]]] = (
            OrderedDict()
        )
        self._max_entries = max(64, int(max_entries))
        self._ttl_seconds = max(30.0, float(ttl_seconds))

    def put(
        self,
        route_scope: str,
        preview_digest: str,
        *,
        decision: str,
        reason: str,
    ) -> None:
        if not route_scope or not preview_digest:
            return
        expires_at = time.monotonic() + self._ttl_seconds
        key = (str(route_scope), str(preview_digest))
        value = {"decision": str(decision), "reason": str(reason)[:1000]}
        with self._lock:
            self._entries[key] = (expires_at, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def get(
        self,
        route_scope: str,
        preview_digest: str,
    ) -> dict[str, str] | None:
        key = (str(route_scope), str(preview_digest))
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if expires_at <= now:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return dict(value)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


DEFAULT_UNIFIED_TRIAGE_CACHE = UnifiedHistoryTriageCache()


def unified_history_triage_schema() -> dict[str, Any]:
    decision_enum = string_schema(enum=["relevant", "rejected", "uncertain"])
    return strict_object(
        {
            "results": array_schema(
                strict_object(
                    {
                        "binding_id": string_schema(),
                        "preview_digest": string_schema(),
                        "design_thinking": decision_enum,
                        "user_distillation": decision_enum,
                        "public_project_work_progress": decision_enum,
                        "reason": string_schema(),
                    }
                )
            )
        }
    )


def compact_cli_triage_payload(payload: dict[str, Any]) -> dict[str, Any]:
    windows = []
    for window in payload.get("windows", []):
        preview = dict(window.get("preview", {}))
        seen = set()
        for field in ("native_summaries", "first_turns", "latest_turns"):
            if field not in preview:
                continue
            unique = []
            for turn in preview[field]:
                key = compact_json(turn, sort_keys=True)
                if key not in seen:
                    seen.add(key)
                    unique.append(turn)
            preview[field] = unique
        windows.append({**window, "preview": preview})
    return {**payload, "windows": windows}


def request_unified_history_triage_json(
    payload: dict[str, Any],
    *,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    config = load_plugin_llm_config()
    if not config.should_try:
        raise PluginLLMError("plugin_llm_disabled_or_missing_api_key")
    if config.api_protocol == "codex_cli":
        payload = compact_cli_triage_payload(payload)
    minimum = 180.0 if config.api_protocol == "codex_cli" else 60.0
    configured_timeout = float(
        timeout_seconds if timeout_seconds is not None else max(minimum, config.timeout_seconds)
    )
    assert_llm_start_window(configured_timeout + 5.0)
    model = config.model_for("fast")
    schema = unified_history_triage_schema()
    system_prompt = compose_cached_system_prompt(
        UNIFIED_TRIAGE_SYSTEM_PROMPT,
        UNIFIED_TRIAGE_RULES,
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": compact_json(
                {
                    "task": UNIFIED_TRIAGE_TASK,
                    "output_schema_enforced_by_provider": True,
                    "payload": {key: value for key, value in payload.items() if key != "operation_id"},
                }
            ),
        },
    ]
    operation_id = str(payload.get("operation_id", ""))
    max_completion_tokens = min(
        4_000,
        240 + 220 * len(payload.get("windows", [])),
    )

    if config.api_protocol == "codex_cli":
        try:
            with llm_provider_slot(configured_timeout + 5.0):
                charge_active_llm_call(UNIFIED_TRIAGE_TASK, operation_id)
                request_timeout = active_llm_timeout(configured_timeout)
                return invoke_codex_cli_structured_json(
                    task=UNIFIED_TRIAGE_TASK,
                    messages=messages,
                    schema=schema,
                    model=model,
                    timeout_seconds=request_timeout,
                    side="plugin",
                    tier="fast",
                )
        except (LLMQuotaExceeded, LLMDeadlineExceeded, LLMStartWindowInsufficient):
            raise
        except Exception as exc:
            raise PluginLLMError(f"unified_triage_cli_failed:{codex_cli_failure_code(exc)}") from exc

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_completion_tokens": max_completion_tokens,
        "response_format": strict_response_format(UNIFIED_TRIAGE_TASK, schema),
    }
    body = maybe_attach_prompt_cache_key(
        body,
        endpoint=config.endpoint,
        cache_key=f"plugin:{UNIFIED_TRIAGE_TASK}",
    )
    body = prepare_structured_body(config.endpoint, body, config.api_protocol)
    req = request.Request(
        structured_api_url(config.endpoint, config.api_protocol),
        data=compact_json(body).encode("utf-8"),
        headers=http_llm_headers(config.api_key),
        method="POST",
    )
    try:
        with llm_provider_slot(configured_timeout + 5.0):
            charge_active_llm_call(UNIFIED_TRIAGE_TASK, operation_id)
            request_timeout = active_llm_timeout(configured_timeout)
            return request_structured_json(
                req, body, request_timeout, task=UNIFIED_TRIAGE_TASK, tier="fast", model=model,
                transport=config.api_protocol,
                expected_schema=schema if config.api_protocol == "codemaker_hub" else None,
            )
    except (LLMQuotaExceeded, LLMDeadlineExceeded, LLMStartWindowInsufficient):
        raise
    except HTTPError as exc:
        raise PluginLLMError(
            f"unified_triage_request_failed:HTTPError:{exc.code}"
        ) from exc
    except URLError as exc:
        reason = (
            type(exc.reason).__name__
            if getattr(exc, "reason", None) is not None
            else "unknown"
        )
        raise PluginLLMError(
            f"unified_triage_request_failed:URLError:{reason}"
        ) from exc
    except StructuredOutputError as exc:
        raise PluginLLMError(
            f"unified_triage_structured_output_invalid:{exc}"
        ) from exc
    except Exception as exc:
        raise PluginLLMError(
            f"unified_triage_request_failed:{type(exc).__name__}"
        ) from exc


def triage_multi_route_history_windows(
    windows: Sequence[Mapping[str, Any]],
    *,
    route_scopes: Sequence[str] = UNIFIED_TRIAGE_ROUTES,
    cache: UnifiedHistoryTriageCache = DEFAULT_UNIFIED_TRIAGE_CACHE,
    caller: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Screen a batch of windows once across multiple routes and populate cache."""

    active_routes = [
        scope for scope in route_scopes if scope in UNIFIED_TRIAGE_ROUTES
    ]
    if not windows or not active_routes:
        return {scope: [] for scope in active_routes}

    selected = list(windows[:UNIFIED_TRIAGE_BATCH_LIMIT])
    results_by_route: dict[str, dict[str, dict[str, str]]] = {
        scope: {} for scope in active_routes
    }
    to_query: list[Mapping[str, Any]] = []
    cheap_gate = triage_cheap_gate_enabled()

    for item in selected:
        binding_id = str(item.get("binding_id", "")).strip()
        preview_digest = str(item.get("preview_digest", "")).strip()
        preview = item.get("preview", {})
        if not binding_id or not preview_digest:
            raise PluginLLMError("unified_triage_input_invalid")
        if cheap_gate:
            is_trivial, reason = classify_trivial_history_window(
                preview if isinstance(preview, Mapping) else {}
            )
            if is_trivial:
                for scope in active_routes:
                    cache.put(
                        scope,
                        preview_digest,
                        decision="rejected",
                        reason=reason,
                    )
                    results_by_route[scope][binding_id] = {
                        "binding_id": binding_id,
                        "preview_digest": preview_digest,
                        "decision": "rejected",
                        "reason": reason,
                    }
                continue
        all_cached = True
        for scope in active_routes:
            cached = cache.get(scope, preview_digest)
            if cached is None:
                all_cached = False
                break
        if all_cached:
            for scope in active_routes:
                cached = cache.get(scope, preview_digest)
                assert cached is not None
                results_by_route[scope][binding_id] = {
                    "binding_id": binding_id,
                    "preview_digest": preview_digest,
                    "decision": cached["decision"],
                    "reason": cached["reason"],
                }
            continue
        to_query.append(item)

    if to_query:
        payload = {
            "enabled_routes": sorted(active_routes),
            "operation_id": sha256_text(
                "\n".join(
                    sorted(str(item.get("preview_digest", "")) for item in to_query)
                )
            ),
            "windows": [
                {
                    "binding_id": str(item.get("binding_id", "")),
                    "preview_digest": str(item.get("preview_digest", "")),
                    "preview": item.get("preview", {}),
                }
                for item in to_query
            ],
        }
        raw = (
            caller(payload)
            if caller is not None
            else request_unified_history_triage_json(payload)
        )
        expected = {
            str(item.get("binding_id", "")): str(item.get("preview_digest", ""))
            for item in to_query
        }
        raw_results = raw.get("results")
        if not isinstance(raw_results, list) or len(raw_results) != len(expected):
            raise PluginLLMError("unified_triage_result_count_invalid")
        seen: set[str] = set()
        pending: list[tuple[str, str, str, str]] = []
        for entry in raw_results:
            if not isinstance(entry, Mapping):
                raise PluginLLMError("unified_triage_result_invalid")
            binding_id = str(entry.get("binding_id", "")).strip()
            preview_digest = str(entry.get("preview_digest", "")).strip()
            reason = " ".join(str(entry.get("reason", "")).split())[:1000]
            if (
                binding_id not in expected
                or binding_id in seen
                or preview_digest != expected[binding_id]
                or not reason
            ):
                raise PluginLLMError("unified_triage_contract_invalid")
            seen.add(binding_id)
            for scope in active_routes:
                decision = str(entry.get(scope, "")).strip().lower()
                if decision not in {"relevant", "rejected", "uncertain"}:
                    raise PluginLLMError("unified_triage_decision_invalid")
                pending.append((scope, preview_digest, decision, reason))
                if scope in results_by_route:
                    results_by_route[scope][binding_id] = {
                        "binding_id": binding_id,
                        "preview_digest": preview_digest,
                        "decision": decision,
                        "reason": reason,
                    }
        if seen != set(expected):
            raise PluginLLMError("unified_triage_result_missing")
        for scope, preview_digest, decision, reason in pending:
            cache.put(scope, preview_digest, decision=decision, reason=reason)

    return {
        scope: [
            results_by_route[scope][str(item.get("binding_id", ""))]
            for item in selected
        ]
        for scope in active_routes
    }


def resolve_local_triage_shortcuts(
    route_scope: str,
    windows: Sequence[Mapping[str, Any]],
    *,
    cache: UnifiedHistoryTriageCache = DEFAULT_UNIFIED_TRIAGE_CACHE,
) -> tuple[dict[str, dict[str, str]], list[dict[str, Any]]]:
    """Resolve trivial windows and unified-triage cache hits before route LLM."""

    resolved: dict[str, dict[str, str]] = {}
    remaining: list[dict[str, Any]] = []
    cheap_gate = triage_cheap_gate_enabled()
    use_cache = unified_history_triage_enabled()
    for item in windows:
        binding_id = str(item.get("binding_id", "")).strip()
        preview_digest = str(item.get("preview_digest", "")).strip()
        preview = item.get("preview", {})
        if cheap_gate and binding_id and preview_digest:
            is_trivial, reason = classify_trivial_history_window(
                preview if isinstance(preview, Mapping) else {}
            )
            if is_trivial:
                resolved[binding_id] = {
                    "binding_id": binding_id,
                    "preview_digest": preview_digest,
                    "decision": "rejected",
                    "reason": reason,
                }
                continue
        if use_cache and binding_id and preview_digest:
            cached = cache.get(route_scope, preview_digest)
            if cached is not None:
                resolved[binding_id] = {
                    "binding_id": binding_id,
                    "preview_digest": preview_digest,
                    "decision": cached["decision"],
                    "reason": cached["reason"],
                }
                continue
        remaining.append(dict(item))
    return resolved, remaining
