from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any, Callable, Iterator, Mapping
from urllib import request
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from .paths import default_home
from .http_client import read_json_response
from .llm_usage import persist_usage
from .structured_outputs import (
    StructuredOutputError,
    structured_output_from_response,
    validate_strict_schema,
)
from .utils import now_iso


INTERNAL_LLM_CALL_ENV = "SHARED_CONTEXT_INTERNAL_LLM_CALL"
INTERNAL_LLM_PROMPT_MARKER = "[shared-context-internal-llm]"
CLI_SANDBOX_DIRNAME = "cli-sandbox"
CODEMAKER_HUB_DEFAULT_ENDPOINT = "http://127.0.0.1:15721/v1"
CODEMAKER_HUB_DEFAULT_MODEL = "deepseek-flash"
_DESKTOP_CODEX_LOCK = threading.Lock()
_desktop_codex_path = ""
_desktop_codex_retry_at = 0.0


def is_internal_llm_call(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(INTERNAL_LLM_CALL_ENV, "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def is_truthy_env(
    name: str,
    *,
    default: bool = False,
    env: Mapping[str, str] | None = None,
) -> bool:
    source = os.environ if env is None else env
    raw = str(source.get(name, "")).strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on", "enabled"}:
        return True
    if raw in {"0", "false", "no", "off", "disabled"}:
        return False
    return default


def int_env(
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
    env: Mapping[str, str] | None = None,
) -> int:
    source = os.environ if env is None else env
    raw = str(source.get(name, "")).strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


def compact_json(value: Any, *, sort_keys: bool = False) -> str:
    """Serialize JSON compactly to avoid wasting prompt tokens on whitespace."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=sort_keys,
        separators=(",", ":"),
    )


def compose_cached_system_prompt(
    system: str,
    static_rules: Mapping[str, Any] | None = None,
    *,
    section_label: str = "规则约束",
) -> str:
    """Keep static rules inside the system prompt for stable KV prefix caching."""

    base = str(system or "").strip()
    if not static_rules:
        return base
    rules_json = compact_json(dict(static_rules))
    return f"{base}\n{section_label}：{rules_json}"


def maybe_attach_prompt_cache_key(
    body: dict[str, Any],
    *,
    endpoint: str,
    cache_key: str,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Attach prompt_cache_key on OpenAI-compatible gateways that accept it.

    DeepSeek performs automatic prefix caching natively and does not require
    (and may reject) unknown request fields, so we never attach it for
    api.deepseek.com.
    """

    host = (urlsplit(str(endpoint or "")).hostname or "").casefold()
    if not cache_key or host == "api.deepseek.com":
        return body
    default_enabled = host == "api.openai.com"
    if not is_truthy_env(
        "SHARED_CONTEXT_LLM_PROMPT_CACHE_KEY_ENABLED",
        default=default_enabled,
        env=env,
    ):
        return body
    updated = dict(body)
    updated["prompt_cache_key"] = str(cache_key)[:64]
    return updated


def resolve_plugin_model(
    default_model: str,
    *,
    tier: str = "main",
    env: Mapping[str, str] | None = None,
) -> str:
    """Select task-appropriate model tier for plugin-side LLM calls."""

    source = os.environ if env is None else env
    normalized = str(tier or "main").strip().casefold()
    if normalized == "fast":
        fast = str(
            source.get("SHARED_CONTEXT_PLUGIN_LLM_FAST_MODEL", "")
        ).strip()
        if fast:
            return fast
    elif normalized == "deep":
        deep = str(
            source.get("SHARED_CONTEXT_USER_DISTILLATION_DEEP_MODEL", "")
        ).strip()
        if deep:
            return deep
    return str(default_model or "").strip()


def resolve_central_model(
    default_model: str,
    *,
    tier: str = "main",
    env: Mapping[str, str] | None = None,
) -> str:
    """Select task-appropriate model tier for central-side LLM calls."""

    source = os.environ if env is None else env
    normalized = str(tier or "main").strip().casefold()
    if normalized == "fast":
        fast = str(
            source.get("SHARED_CONTEXT_CENTRAL_LLM_FAST_MODEL", "")
        ).strip()
        if fast:
            return fast
    return str(default_model or "").strip()


@dataclass(frozen=True)
class LLMUsageRecord:
    task: str
    side: str
    tier: str
    model: str
    transport: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    prompt_cache_hit_tokens: int = 0
    prompt_cache_miss_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0
    status: str = "ok"
    error: str = ""
    timestamp: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "side": self.side,
            "tier": self.tier,
            "model": self.model,
            "transport": self.transport,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "prompt_cache_hit_tokens": self.prompt_cache_hit_tokens,
            "prompt_cache_miss_tokens": self.prompt_cache_miss_tokens,
            "total_tokens": self.total_tokens,
            "latency_ms": self.latency_ms,
            "status": self.status,
            "error": self.error,
            "timestamp": self.timestamp,
        }


def extract_usage_metrics(data: Mapping[str, Any]) -> dict[str, int]:
    """Extract normalized token & KV cache hit counts across DeepSeek / OpenAI."""

    usage = data.get("usage")
    if not isinstance(usage, Mapping):
        return {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 0,
            "total_tokens": 0,
        }
    prompt_tokens = int(
        usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0
    )
    completion_tokens = int(
        usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
    )
    total_tokens = int(
        usage.get("total_tokens", prompt_tokens + completion_tokens) or 0
    )

    hit_tokens = usage.get("prompt_cache_hit_tokens")
    miss_tokens = usage.get("prompt_cache_miss_tokens")
    if hit_tokens is None:
        details = (
            usage.get("prompt_tokens_details")
            or usage.get("input_tokens_details")
            or {}
        )
        if isinstance(details, Mapping) and "cached_tokens" in details:
            hit_tokens = details.get("cached_tokens", 0)
    hit = max(0, int(hit_tokens or 0))
    if miss_tokens is not None:
        miss = max(0, int(miss_tokens or 0))
    else:
        miss = max(0, prompt_tokens - hit)
    return {
        "prompt_tokens": max(0, prompt_tokens),
        "completion_tokens": max(0, completion_tokens),
        "prompt_cache_hit_tokens": hit,
        "prompt_cache_miss_tokens": miss,
        "total_tokens": max(0, total_tokens),
    }


class LLMUsageCollector:
    """Thread-safe collector for sanitized LLM token and cache-hit metrics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: list[LLMUsageRecord] = []

    def record(self, item: LLMUsageRecord) -> None:
        with self._lock:
            self._records.append(item)

    def records(self) -> list[LLMUsageRecord]:
        with self._lock:
            return list(self._records)

    def summary(self) -> dict[str, Any]:
        items = self.records()
        prompt_tokens = sum(item.prompt_tokens for item in items)
        completion_tokens = sum(item.completion_tokens for item in items)
        hit_tokens = sum(item.prompt_cache_hit_tokens for item in items)
        miss_tokens = sum(item.prompt_cache_miss_tokens for item in items)
        total_tokens = sum(item.total_tokens for item in items)
        latency_ms = sum(item.latency_ms for item in items)
        ok_calls = sum(1 for item in items if item.status == "ok")
        by_task: dict[str, dict[str, int]] = {}
        for item in items:
            bucket = by_task.setdefault(
                item.task,
                {
                    "calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "prompt_cache_hit_tokens": 0,
                    "prompt_cache_miss_tokens": 0,
                    "latency_ms": 0,
                },
            )
            bucket["calls"] += 1
            bucket["prompt_tokens"] += item.prompt_tokens
            bucket["completion_tokens"] += item.completion_tokens
            bucket["prompt_cache_hit_tokens"] += item.prompt_cache_hit_tokens
            bucket["prompt_cache_miss_tokens"] += item.prompt_cache_miss_tokens
            bucket["latency_ms"] += item.latency_ms
        cache_hit_ratio = (
            round(hit_tokens / prompt_tokens, 4) if prompt_tokens > 0 else 0.0
        )
        # Equivalent uncached input units under DeepSeek's 1:10 cache-hit ratio
        # (1 hit token == 0.1 miss token, 1 output token == 1.5x or 4x miss; we
        # report both raw tokens and effective_input_units for transparent math).
        effective_input_units = round(miss_tokens + 0.1 * hit_tokens, 2)
        return {
            "calls": len(items),
            "ok_calls": ok_calls,
            "failed_calls": len(items) - ok_calls,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "prompt_cache_hit_tokens": hit_tokens,
            "prompt_cache_miss_tokens": miss_tokens,
            "cache_hit_ratio": cache_hit_ratio,
            "effective_input_units": effective_input_units,
            "total_tokens": total_tokens,
            "latency_ms": latency_ms,
            "by_task": by_task,
        }


_ACTIVE_USAGE_COLLECTOR: ContextVar[LLMUsageCollector | None] = ContextVar(
    "shared_context_llm_usage_collector",
    default=None,
)
_GLOBAL_USAGE_LOCK = threading.Lock()
_GLOBAL_USAGE_COLLECTORS: list[LLMUsageCollector] = []
_PROCESS_USAGE_MAX_RECORDS = 200
_PROCESS_USAGE_LOCK = threading.Lock()
_PROCESS_USAGE_TOTALS: dict[str, int] = {
    "calls": 0,
    "ok_calls": 0,
    "error_calls": 0,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "prompt_cache_hit_tokens": 0,
    "prompt_cache_miss_tokens": 0,
    "total_tokens": 0,
    "total_latency_ms": 0,
}
_PROCESS_USAGE_BY_TASK: dict[str, dict[str, int]] = {}
_PROCESS_USAGE_RECENT: list[dict[str, Any]] = []


def process_llm_usage_summary() -> dict[str, Any]:
    """Return bounded cumulative LLM usage telemetry for the current process."""

    with _PROCESS_USAGE_LOCK:
        totals = dict(_PROCESS_USAGE_TOTALS)
        by_task = {k: dict(v) for k, v in _PROCESS_USAGE_BY_TASK.items()}
        recent_count = len(_PROCESS_USAGE_RECENT)
    prompt_total = totals["prompt_tokens"]
    hit_ratio = (
        round(totals["prompt_cache_hit_tokens"] / prompt_total, 4)
        if prompt_total > 0
        else 0.0
    )
    return {
        **totals,
        "cache_hit_ratio": hit_ratio,
        "by_task": by_task,
        "recent_recorded": recent_count,
    }


@contextmanager
def llm_usage_scope(
    collector: LLMUsageCollector | None = None,
    *,
    capture_worker_threads: bool = True,
) -> Iterator[LLMUsageCollector]:
    target = collector if collector is not None else LLMUsageCollector()
    token = _ACTIVE_USAGE_COLLECTOR.set(target)
    if capture_worker_threads:
        with _GLOBAL_USAGE_LOCK:
            _GLOBAL_USAGE_COLLECTORS.append(target)
    try:
        yield target
    finally:
        _ACTIVE_USAGE_COLLECTOR.reset(token)
        if capture_worker_threads:
            with _GLOBAL_USAGE_LOCK:
                if target in _GLOBAL_USAGE_COLLECTORS:
                    _GLOBAL_USAGE_COLLECTORS.remove(target)


def record_llm_usage(
    *,
    task: str,
    side: str,
    tier: str,
    model: str,
    transport: str,
    response_data: Mapping[str, Any] | None = None,
    latency_ms: int = 0,
    status: str = "ok",
    error: str = "",
) -> LLMUsageRecord:
    try:
        metrics = extract_usage_metrics(response_data or {})
    except (TypeError, ValueError, OverflowError):
        metrics = extract_usage_metrics({})
    item = LLMUsageRecord(
        task=str(task),
        side=str(side),
        tier=str(tier),
        model=str(model),
        transport=str(transport),
        prompt_tokens=metrics["prompt_tokens"],
        completion_tokens=metrics["completion_tokens"],
        prompt_cache_hit_tokens=metrics["prompt_cache_hit_tokens"],
        prompt_cache_miss_tokens=metrics["prompt_cache_miss_tokens"],
        total_tokens=metrics["total_tokens"],
        latency_ms=max(0, int(latency_ms)),
        status=str(status),
        error=str(error)[:240],
    )
    persist_usage(item, measured=bool(item.total_tokens or item.prompt_tokens or item.completion_tokens))
    with _PROCESS_USAGE_LOCK:
        _PROCESS_USAGE_TOTALS["calls"] += 1
        if item.status == "ok":
            _PROCESS_USAGE_TOTALS["ok_calls"] += 1
        else:
            _PROCESS_USAGE_TOTALS["error_calls"] += 1
        _PROCESS_USAGE_TOTALS["prompt_tokens"] += item.prompt_tokens
        _PROCESS_USAGE_TOTALS["completion_tokens"] += item.completion_tokens
        _PROCESS_USAGE_TOTALS["prompt_cache_hit_tokens"] += item.prompt_cache_hit_tokens
        _PROCESS_USAGE_TOTALS["prompt_cache_miss_tokens"] += item.prompt_cache_miss_tokens
        _PROCESS_USAGE_TOTALS["total_tokens"] += item.total_tokens
        _PROCESS_USAGE_TOTALS["total_latency_ms"] += item.latency_ms
        task_bucket = _PROCESS_USAGE_BY_TASK.setdefault(
            item.task,
            {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0},
        )
        task_bucket["calls"] += 1
        task_bucket["prompt_tokens"] += item.prompt_tokens
        task_bucket["completion_tokens"] += item.completion_tokens
        task_bucket["cache_hit_tokens"] += item.prompt_cache_hit_tokens
        _PROCESS_USAGE_RECENT.append(item.to_dict())
        if len(_PROCESS_USAGE_RECENT) > _PROCESS_USAGE_MAX_RECORDS:
            del _PROCESS_USAGE_RECENT[: len(_PROCESS_USAGE_RECENT) - _PROCESS_USAGE_MAX_RECORDS]

    active = _ACTIVE_USAGE_COLLECTOR.get()
    delivered: set[int] = set()
    if active is not None:
        active.record(item)
        delivered.add(id(active))
    with _GLOBAL_USAGE_LOCK:
        listeners = list(_GLOBAL_USAGE_COLLECTORS)
    for listener in listeners:
        if id(listener) not in delivered:
            listener.record(item)
    return item


def http_llm_headers(api_key: str = "") -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = str(api_key or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def codemaker_hub_status(
    endpoint: str = CODEMAKER_HUB_DEFAULT_ENDPOINT,
    timeout: float = 2.0,
) -> dict[str, Any]:
    """Probe the local CodeMaker Hub OpenAI-compatible proxy without needing an API key."""

    base = str(endpoint or CODEMAKER_HUB_DEFAULT_ENDPOINT).strip().rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/models"):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
            break
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return {
            "status": "error",
            "reason": "codemaker_hub_invalid_endpoint",
            "endpoint": base,
            "default_model": CODEMAKER_HUB_DEFAULT_MODEL,
        }
    req = request.Request(
        base + "/models",
        headers={"Accept": "application/json"},
        method="GET",
    )
    started = time.monotonic()
    try:
        with request.urlopen(req, timeout=timeout) as response:
            data = read_json_response(
                response,
                timeout_seconds=timeout,
                started_monotonic=started,
                max_bytes=1024 * 1024,
            )
    except Exception as exc:
        return {
            "status": "error",
            "reason": "codemaker_hub_unreachable",
            "error_type": type(exc).__name__,
            "endpoint": base,
            "default_model": CODEMAKER_HUB_DEFAULT_MODEL,
        }
    items = data.get("data") if isinstance(data, Mapping) else None
    if not isinstance(items, list):
        return {
            "status": "error",
            "reason": "codemaker_hub_invalid_response",
            "endpoint": base,
            "default_model": CODEMAKER_HUB_DEFAULT_MODEL,
        }
    model_ids = [
        str(item.get("id", "")).strip()
        for item in items
        if isinstance(item, Mapping) and str(item.get("id", "")).strip()
    ]
    return {
        "status": "ok",
        "reason": "codemaker_hub_ready",
        "endpoint": base,
        "model_count": len(model_ids),
        "default_model": (
            CODEMAKER_HUB_DEFAULT_MODEL
            if CODEMAKER_HUB_DEFAULT_MODEL in model_ids
            else (model_ids[0] if model_ids else CODEMAKER_HUB_DEFAULT_MODEL)
        ),
        "latency_ms": round((time.monotonic() - started) * 1000),
    }


def request_structured_json(
    req: request.Request, body: Mapping[str, Any], timeout: float, *,
    task: str, model: str, tier: str, side: str = "plugin", transport: str = "chat_completions",
    expected_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    data = None
    status = "error"
    try:
        with request.urlopen(req, timeout=timeout) as response:
            data = read_json_response(response, timeout_seconds=timeout, started_monotonic=started)
        result = structured_output_from_response(
            data,
            request_body=body,
            expected_schema=expected_schema,
        )
        status = "ok"
        return result
    finally:
        record_llm_usage(
            task=task, side=side, tier=tier, model=model, transport=transport,
            response_data=data, status=status, latency_ms=round((time.monotonic() - started) * 1000),
        )


def cli_sandbox_root(home: Path | None = None) -> Path:
    """Return an isolated empty directory outside every business workspace."""

    configured = os.environ.get("SHARED_CONTEXT_CLI_SANDBOX_DIR", "").strip()
    if configured:
        root = Path(configured).expanduser().resolve()
    else:
        base = default_home() if home is None else Path(home).expanduser()
        root = (base / "runtime" / CLI_SANDBOX_DIRNAME).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def is_cli_sandbox_path(path: Path | str, home: Path | None = None) -> bool:
    try:
        candidate = Path(path).expanduser().resolve()
    except OSError:
        return False
    parts = [part.casefold() for part in candidate.parts]
    if CLI_SANDBOX_DIRNAME in parts and "runtime" in parts:
        return True
    try:
        sandbox = cli_sandbox_root(home)
        return candidate == sandbox or sandbox in candidate.parents
    except OSError:
        return False


def _extract_json_object_text(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("{") and text.endswith("}"):
        return text
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fenced:
        return fenced.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text


@dataclass(frozen=True)
class CodexProvider:
    name: str = "openai"
    model: str = ""
    base_url: str = ""
    token: str = field(default="", repr=False)
    supports_websockets: bool = False

    def overrides(self) -> list[str]:
        if not self.base_url:
            return []
        settings = {
            "name": self.name,
            "base_url": self.base_url,
            "wire_api": "responses",
            "requires_openai_auth": False,
            "supports_websockets": self.supports_websockets,
        }
        if self.token:
            settings["env_key"] = "SC_CODEX_PROVIDER_TOKEN"
        args = ["-c", "model_provider=" + json.dumps(self.name)]
        for key, value in settings.items():
            args.extend(["-c", f"model_providers.{self.name}.{key}={json.dumps(value)}"])
        return args


def codex_provider() -> CodexProvider:
    """Read only model routing from the user's CLI configuration, never its tools or hooks."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    try:
        config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
        if config.get("profile"):
            config.update(config["profiles"][config["profile"]])
        name = config.get("model_provider", "openai")
        model = config.get("model", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not isinstance(model, str):
            raise ValueError
        if model and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}", model):
            raise ValueError
        if name == "openai" and not config.get("openai_base_url"):
            return CodexProvider(model=model)
        provider = config["model_providers"][name]
        address = provider["base_url"]
        url = urlsplit(address)
        if (
            url.scheme not in {"http", "https"} or not url.hostname or url.port == 0
            or url.username or url.password or url.query or url.fragment
            or provider.get("wire_api", "responses") != "responses"
            or provider.get("requires_openai_auth") or provider.get("http_headers")
            or provider.get("env_http_headers") or provider.get("query_params")
        ):
            raise ValueError
        env_key = provider.get("env_key")
        token = provider.get("experimental_bearer_token", "")
        if env_key:
            if token or env_key.upper().startswith(("SHARED_CONTEXT_", "QZ_MCP_")):
                raise ValueError
            token = os.environ.get(env_key, "")
            if not token:
                raise RuntimeError("codex_cli_provider_key_missing")
        if not isinstance(token, str) or any(ord(char) < 32 for char in token):
            raise ValueError
        return CodexProvider(name, model, address, token, provider.get("supports_websockets") is True)
    except FileNotFoundError:
        return CodexProvider()
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        raise RuntimeError("codex_cli_provider_invalid") from None


def build_codex_cli_command(
    *,
    schema_path: Path,
    output_path: Path,
    sandbox_dir: Path,
    model: str = "",
    env: Mapping[str, str] | None = None,
    provider: CodexProvider | None = None,
) -> list[str]:
    """Construct an isolated, non-interactive, read-only codex exec command."""

    source = os.environ if env is None else env
    codex_bin = codex_executable(source)
    command = [
        codex_bin,
        "exec",
        "--skip-git-repo-check",
        "--ephemeral",
        "--ignore-user-config",
        "--sandbox",
        "read-only",
        "-C",
        str(sandbox_dir),
        "-c",
        "mcp_servers={}",
        "-c",
        'web_search="disabled"',
        "--disable", "hooks",
        "--disable", "shell_tool",
        "--disable", "apps",
        "--disable", "plugins",
        "--no-subagents",
        "--output-schema",
        str(schema_path),
        "-o",
        str(output_path),
    ]
    if provider is not None:
        command.extend(provider.overrides())
    if model.strip():
        command.extend(["--model", str(model).strip()])
    command.append("-")
    return command


def codex_executable(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    configured = source.get("SHARED_CONTEXT_CODEX_CLI_BIN", "").strip()
    if configured:
        return configured
    hint = Path(source.get("SHARED_CONTEXT_CODEX_CLI_HINT", ""))
    if hint.is_absolute() and hint.is_file():
        return str(hint)
    if os.name != "nt":
        return shutil.which("codex", path=source.get("PATH")) or "codex"
    desktop = _desktop_codex()
    if desktop:
        return desktop
    appx_root = Path(source.get("ProgramFiles", r"C:/Program Files")) / "WindowsApps"
    if appx_root.is_absolute():
        try:
            candidates = appx_root.glob("OpenAI.Codex_*/app/resources/codex.exe")
            latest = max(
                (path for path in candidates if path.is_file()),
                key=lambda path: path.stat().st_mtime, default=None,
            )
            if latest:
                return str(latest)
        except OSError:
            pass
    for directory in source.get("PATH", "").split(os.pathsep):
        folder = Path(directory.strip('"'))
        if folder.is_absolute() and (folder / "codex.exe").is_file():
            return str(folder / "codex.exe")
    npm = Path(source.get("APPDATA", "")) / "npm/node_modules/@openai/codex"
    if npm.is_absolute():
        for folder in (npm / "node_modules/@openai/codex-win32-x64", npm):
            executable = folder / "vendor/x86_64-pc-windows-msvc/codex/codex.exe"
            if executable.is_file():
                return str(executable)
    fixed_paths = [
        Path.home() / "AppData/Local/Microsoft/WindowsApps/codex.exe",
        Path(source.get("LOCALAPPDATA", "")) / "Microsoft/WindowsApps/codex.exe",
    ]
    for path in fixed_paths:
        if path.is_absolute() and path.is_file():
            return str(path)
    return ""


def _desktop_codex() -> str:
    global _desktop_codex_path, _desktop_codex_retry_at
    with _DESKTOP_CODEX_LOCK:
        if _desktop_codex_path and Path(_desktop_codex_path).is_file():
            return _desktop_codex_path
        if time.monotonic() < _desktop_codex_retry_at:
            return ""
        _desktop_codex_path = _probe_desktop_codex()
        _desktop_codex_retry_at = 0.0 if _desktop_codex_path else time.monotonic() + 10.0
        return _desktop_codex_path


def _probe_desktop_codex() -> str:
    shell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
             "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation"],
            capture_output=True, stdin=subprocess.DEVNULL, env=codex_child_env(),
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=8,
        )
        location = Path(result.stdout.decode("utf-8-sig").strip())
        executable = location / "app/resources/codex.exe"
        if not result.returncode and location.is_absolute() and executable.is_file():
            return str(executable)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        pass
    return ""


def codex_child_env() -> dict[str, str]:
    excluded = {name for name in os.environ if name.startswith(("SHARED_CONTEXT_", "QZ_MCP_"))}
    excluded.update(os.environ.get(name, "") for name in excluded.copy() if name.endswith("_API_KEY_ENV"))
    excluded.update({"DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "PYTHONPATH", "PYTHONHOME", "CODEX_THREAD_ID", "SC_CODEX_PROVIDER_TOKEN"})
    return {**{key: value for key, value in os.environ.items() if key not in excluded},
            INTERNAL_LLM_CALL_ENV: "1"}


def codex_cli_failure_code(error: Exception) -> str:
    if isinstance(error, TimeoutError):
        return "codex_cli_timeout"
    if isinstance(error, StructuredOutputError):
        return "codex_cli_invalid_output"
    reason = str(error)
    if reason in {
        "codex_cli_missing", "codex_cli_provider_key_missing", "codex_cli_provider_invalid",
        "codex_cli_auth_failed", "codex_cli_rate_limited", "codex_cli_model_unavailable",
    }:
        return reason
    if re.fullmatch(r"codex_cli_exit_-?\d{1,10}", reason):
        return reason
    if reason.startswith("codex_cli_spawn_failed:"):
        return "codex_cli_spawn_failed"
    return "codex_cli_failed"


@lru_cache(maxsize=16)
def _probe_codex_help_flags(executable: str, mtime_ns: int, size: int) -> frozenset[str]:
    result = subprocess.run(
        [executable, "--help"], stdin=subprocess.DEVNULL, capture_output=True,
        timeout=3, check=True, env=codex_child_env(), cwd=tempfile.gettempdir(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    tokens = result.stdout.decode("utf-8", errors="ignore").split()
    return frozenset(tok for tok in tokens if tok.startswith("--"))


def _codex_help_flag_support(executable: str, flag: str) -> bool | None:
    try:
        path = Path(executable)
        if not path.is_absolute():
            resolved = shutil.which(executable)
            if not resolved:
                return None
            path = Path(resolved)
        stat = path.stat()
        return flag in _probe_codex_help_flags(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, subprocess.SubprocessError):
        return None


def codex_no_daemon_support(executable: str) -> bool | None:
    return _codex_help_flag_support(executable, "--no-daemon")


def codex_bypass_hook_trust_support(executable: str) -> bool | None:
    return _codex_help_flag_support(executable, "--dangerously-bypass-hook-trust")


def codex_cli_status() -> dict[str, Any]:
    executable = codex_executable()
    if not executable:
        return {"status": "error", "reason": "codex_cli_missing"}
    try:
        def probe(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [executable, *args], stdin=subprocess.DEVNULL, capture_output=True,
                timeout=4, env=codex_child_env(), cwd=tempfile.gettempdir(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        help_result = probe("exec", "--help")
        if help_result.returncode or not all(
            flag in help_result.stdout
            for flag in (b"--output-schema", b"--ephemeral", b"--no-subagents", b"--ignore-user-config")
        ):
            return {"status": "error", "reason": "codex_cli_incompatible"}
        provider = codex_provider()
        if not provider.base_url and probe("login", "status").returncode:
            return {"status": "error", "reason": "codex_cli_login_required"}
    except RuntimeError as error:
        return {"status": "error", "reason": str(error)}
    except subprocess.TimeoutExpired:
        return {"status": "error", "reason": "codex_cli_timeout"}
    except OSError:
        return {"status": "error", "reason": "codex_cli_missing"}
    status: dict[str, Any] = {
        "status": "ok", "reason": "codex_cli_ready", "provider": provider.name, "default_model": provider.model,
    }
    if os.name == "nt":
        path = Path(executable).as_posix().casefold()
        if path.endswith("/app/resources/codex.exe"):
            status["cli_source"] = "desktop"
        elif "/node_modules/@openai/codex/" in path or path.endswith("/npm/codex.cmd"):
            status["cli_source"] = "npm"
        else:
            status["cli_source"] = "other"
        status["supports_no_daemon"] = codex_no_daemon_support(executable)
        try:
            version = probe("--version")
            match = re.fullmatch(rb"codex(?:-cli)?\s+([0-9][\w.+-]*)", version.stdout.strip())
            if not version.returncode and match:
                status["cli_version"] = match[1].decode("ascii")
        except (OSError, subprocess.TimeoutExpired):
            pass
    return status


def build_codex_cli_prompt(
    *,
    messages: list[Mapping[str, str]],
    task: str,
) -> str:
    """Build a single-turn no-tool prompt with an explicit anti-loop marker."""

    sections = [
        INTERNAL_LLM_PROMPT_MARKER,
        f"task={task}",
        "重要约束：这是单轮纯结构化推理任务。严禁调用任何工具、命令、文件读写或 MCP；只依据下方输入返回符合指定 JSON Schema 的唯一 JSON 对象。",
    ]
    for msg in messages:
        role = str(msg.get("role", "user")).strip().upper()
        content = str(msg.get("content", "")).strip()
        if content:
            sections.append(f"<{role}>\n{content}\n</{role}>")
    return "\n\n".join(sections)


def invoke_codex_cli_structured_json(
    *,
    task: str,
    messages: list[Mapping[str, str]],
    schema: Mapping[str, Any],
    model: str = "",
    timeout_seconds: float = 120.0,
    side: str = "plugin",
    tier: str = "main",
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute one structured JSON inference via isolated `codex exec`."""

    validate_strict_schema(schema)
    provider = codex_provider()
    model = model.strip() or provider.model
    sandbox_dir = cli_sandbox_root()
    prompt_text = build_codex_cli_prompt(messages=messages, task=task)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(
        prefix="sc_codex_llm_",
        dir=str(sandbox_dir),
    ) as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        schema_path = tmp_dir / "schema.json"
        output_path = tmp_dir / "output.json"
        schema_path.write_text(
            compact_json(dict(schema)),
            encoding="utf-8",
        )
        command = build_codex_cli_command(
            schema_path=schema_path,
            output_path=output_path,
            sandbox_dir=tmp_dir,
            model=model,
            provider=provider,
        )
        if not command[0] and runner is None:
            raise RuntimeError("codex_cli_missing")
        child_env = codex_child_env()
        if provider.token:
            child_env["SC_CODEX_PROVIDER_TOKEN"] = provider.token
        popen_kwargs: dict[str, Any] = {
            "input": prompt_text,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": max(1.0, float(timeout_seconds)),
            "cwd": str(tmp_dir),
            "env": child_env,
            "shell": False,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(
                subprocess,
                "CREATE_NO_WINDOW",
                0x08000000,
            )

        exec_fn = subprocess.run if runner is None else runner
        try:
            completed = exec_fn(command, **popen_kwargs)
        except subprocess.TimeoutExpired as exc:
            record_llm_usage(
                task=task,
                side=side,
                tier=tier,
                model=model or "codex-cli",
                transport="codex_cli",
                latency_ms=round((time.monotonic() - started) * 1000),
                status="timeout",
                error="codex_cli_timeout",
            )
            raise TimeoutError("codex_cli_timeout") from exc
        except OSError as exc:
            record_llm_usage(
                task=task,
                side=side,
                tier=tier,
                model=model or "codex-cli",
                transport="codex_cli",
                latency_ms=round((time.monotonic() - started) * 1000),
                status="error",
                error=f"codex_cli_spawn_failed:{type(exc).__name__}",
            )
            raise RuntimeError(
                f"codex_cli_spawn_failed:{type(exc).__name__}"
            ) from exc

        elapsed_ms = round((time.monotonic() - started) * 1000)
        returncode = int(getattr(completed, "returncode", 1))
        if returncode != 0:
            stderr = str(getattr(completed, "stderr", "")).lower()
            reason = f"codex_cli_exit_{returncode}"
            if "401 unauthorized" in stderr or "incorrect api key" in stderr:
                reason = "codex_cli_auth_failed"
            elif "429 too many requests" in stderr or "usage limit" in stderr:
                reason = "codex_cli_rate_limited"
            elif "model_not_found" in stderr or "model is not supported" in stderr:
                reason = "codex_cli_model_unavailable"
            record_llm_usage(
                task=task,
                side=side,
                tier=tier,
                model=model or "codex-cli",
                transport="codex_cli",
                latency_ms=elapsed_ms,
                status="error",
                error=reason,
            )
            raise RuntimeError(reason)

        raw_output = ""
        if output_path.is_file():
            raw_output = output_path.read_text(encoding="utf-8", errors="replace")
        if not raw_output.strip():
            raw_output = str(getattr(completed, "stdout", "") or "")
        extracted = _extract_json_object_text(raw_output)
        if not extracted:
            record_llm_usage(
                task=task,
                side=side,
                tier=tier,
                model=model or "codex-cli",
                transport="codex_cli",
                latency_ms=elapsed_ms,
                status="invalid_output",
                error="structured_output_content_required",
            )
            raise StructuredOutputError("structured_output_content_required")
        try:
            parsed = json.loads(extracted)
        except json.JSONDecodeError as exc:
            record_llm_usage(
                task=task,
                side=side,
                tier=tier,
                model=model or "codex-cli",
                transport="codex_cli",
                latency_ms=elapsed_ms,
                status="invalid_output",
                error="structured_output_json_invalid",
            )
            raise StructuredOutputError("structured_output_json_invalid") from exc
        if not isinstance(parsed, dict):
            record_llm_usage(
                task=task,
                side=side,
                tier=tier,
                model=model or "codex-cli",
                transport="codex_cli",
                latency_ms=elapsed_ms,
                status="invalid_output",
                error="structured_output_object_required",
            )
            raise StructuredOutputError("structured_output_object_required")
        try:
            Draft202012Validator(schema).validate(parsed)
        except ValidationError as exc:
            record_llm_usage(
                task=task,
                side=side,
                tier=tier,
                model=model or "codex-cli",
                transport="codex_cli",
                latency_ms=elapsed_ms,
                status="invalid_output",
                error="structured_output_schema_invalid",
            )
            raise StructuredOutputError("structured_output_schema_invalid") from exc
        record_llm_usage(
            task=task,
            side=side,
            tier=tier,
            model=model or "codex-cli",
            transport="codex_cli",
            latency_ms=elapsed_ms,
            status="ok",
        )
        return parsed
