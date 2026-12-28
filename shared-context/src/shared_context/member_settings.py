from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from .contracts.http_client import read_json_response
from .contracts.llm_transport import (
    CODEMAKER_HUB_DEFAULT_ENDPOINT,
    CODEMAKER_HUB_DEFAULT_MODEL,
    codex_child_env,
    codex_cli_status,
    codex_executable,
    codex_provider,
    codemaker_hub_status,
    compact_json,
    http_llm_headers,
    invoke_codex_cli_structured_json,
    request_structured_json,
)
from .contracts.paths import ContextPaths
from .contracts.storage import process_file_lock
from .contracts.structured_outputs import (
    LLM_API_PROTOCOLS,
    StructuredOutputError,
    prepare_structured_body,
    strict_object,
    strict_response_format,
    string_schema,
    structured_api_url,
)

PLUGIN_PREFIX = "SHARED_CONTEXT_PLUGIN_LLM_"
API_KEY_NAME = PLUGIN_PREFIX + "API_KEY"
CLI_MODEL = PLUGIN_PREFIX + "CLI_MODEL"
HTTP_PROTOCOL = PLUGIN_PREFIX + "HTTP_PROTOCOL"
ENDPOINT_DEFAULTS = {
    "codemaker_hub": CODEMAKER_HUB_DEFAULT_ENDPOINT,
    "chat_completions": "https://api.openai.com/v1",
    "responses": "http://127.0.0.1:15721/v1",
}
MODEL_DEFAULTS = {
    "codemaker_hub": CODEMAKER_HUB_DEFAULT_MODEL,
}
RECOMMENDED_CODEMAKER_HUB_MODELS: tuple[str, ...] = (
    "deepseek-flash",
    "qwen3.8-flash",
    "qwen4-aegis-max",
    "auto_qwen_execute",
    "auto_deepseek_execute",
    "kimi-k3.1-pro-highspeed",
    "kimi-k3.2-flash",
    "MiniMax-M4",
    "gemini-3.8-flash",
    "gemini-4-carbon",
    "gpt-6-sol",
    "glm-5.3-flash",
    "glm-5.4",
    "claude-sonnet-5-6-youdao-hc",
)
AGENT_ONLY_CODEMAKER_HUB_MODELS: frozenset[str] = frozenset(
    {
        "gpt-6.2-astra-hc-yd",
        "gpt-6.3-astra-youdao-hc",
    }
)
MODEL_LIST_TIMEOUT_SECONDS = 8.0
MODEL_LIST_LIMIT = 2000


def is_known_agent_only_model(model_id: str) -> bool:
    clean = str(model_id or "").strip().casefold()
    if not clean:
        return False
    if clean in AGENT_ONLY_CODEMAKER_HUB_MODELS:
        return True
    return "astra" in clean and ("youdao" in clean or "hc-yd" in clean)


def settings_protocol(settings: dict[str, Any], default: str) -> str:
    protocol = single_line(settings.get("api_protocol", default), "api_protocol", 32)
    if protocol not in LLM_API_PROTOCOLS:
        raise ValueError("invalid_api_protocol")
    return protocol


def read_member_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, value = stripped.split("=", 1)
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            try:
                value = json.loads(value)
            except ValueError:
                value = value[1:-1]
        elif len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1]
        if isinstance(value, str):
            values[name] = value
    return values


def managed_plugin_values() -> dict[str, str]:
    explicit = os.environ.get("SHARED_CONTEXT_ENV_FILE", "").strip()
    if not explicit or Path(explicit).name != "member.env":
        return {}
    values = read_member_env(Path(explicit).expanduser())
    reference = values.get(PLUGIN_PREFIX + "API_KEY_ENV", API_KEY_NAME)
    return {
        name: value for name, value in values.items()
        if name.startswith(PLUGIN_PREFIX) or name in {reference, "SHARED_CONTEXT_USER_DISTILLATION_DEEP_MODEL"}
    }


def member_settings_status(home: Path | None = None) -> dict[str, Any]:
    path = ContextPaths(home).root / "member.env"
    file_values = read_member_env(path)
    values = {**os.environ, **file_values}
    reference = values.get(PLUGIN_PREFIX + "API_KEY_ENV", API_KEY_NAME)
    key = values.get(reference, "").strip()
    api_key_present = bool(key) and key.lower() not in {
        "replace-with-your-api-key", "your-api-key",
    }
    raw_protocol = values.get(PLUGIN_PREFIX + "API_PROTOCOL", "").strip()
    if raw_protocol:
        protocol = raw_protocol
    elif api_key_present or values.get(PLUGIN_PREFIX + "ENDPOINT", "").strip():
        protocol = "chat_completions"
    else:
        protocol = "codemaker_hub"
    endpoint = values.get(PLUGIN_PREFIX + "ENDPOINT", "")
    model = values.get(PLUGIN_PREFIX + "MODEL", "")
    return {
        "status": "ok",
        "settings_path": str(path),
        "endpoint": endpoint,
        "model": model,
        "api_protocol": protocol,
        "http_protocol": values.get(HTTP_PROTOCOL, "") if protocol == "codex_cli" else protocol,
        "cli_model": values.get(CLI_MODEL, ""),
        "cli_supported": True,
        "fast_model": values.get(PLUGIN_PREFIX + "FAST_MODEL", ""),
        "deep_model": values.get("SHARED_CONTEXT_USER_DISTILLATION_DEEP_MODEL", ""),
        "endpoint_defaults": dict(ENDPOINT_DEFAULTS),
        "model_defaults": dict(MODEL_DEFAULTS),
        "recommended_codemaker_hub_models": list(RECOMMENDED_CODEMAKER_HUB_MODELS),
        "enabled": values.get(PLUGIN_PREFIX + "ENABLED", "auto"),
        "api_key_present": api_key_present,
    }


def single_line(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"invalid_{name}")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"invalid_{name}")
    return value.strip()


def validate_endpoint(value: Any) -> str:
    endpoint = single_line(value, "endpoint", 2048).rstrip("/")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        raise ValueError("invalid_endpoint") from None
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
        or parsed.username or parsed.password or parsed.query or parsed.fragment
        or port == 0
    ):
        raise ValueError("invalid_endpoint")
    return endpoint


class NoModelListRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def list_codex_models() -> dict[str, Any]:
    executable = codex_executable()
    if not executable:
        return {"status": "error", "reason": "codex_cli_missing"}
    try:
        result = subprocess.run(
            [executable, "debug", "models"], cwd=tempfile.gettempdir(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=codex_child_env(), timeout=12, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"status": "error", "reason": "model_list_timeout"}
    except OSError:
        return {"status": "error", "reason": "codex_cli_missing"}
    if result.returncode:
        return {"status": "error", "reason": "codex_catalog_unavailable"}
    try:
        catalog = json.loads(result.stdout)
    except (ValueError, RecursionError):
        return {"status": "error", "reason": "model_list_invalid_response"}
    entries = catalog.get("models") if isinstance(catalog, dict) else catalog
    if not isinstance(entries, list):
        return {"status": "error", "reason": "model_list_invalid_response"}
    choices = {}
    for item in entries:
        if not isinstance(item, dict) or item.get("visibility", "list") != "list" or item.get("hidden"):
            continue
        try:
            identifier = cli_model_id(item.get("slug", ""))
        except ValueError:
            continue
        if not identifier or identifier in choices:
            continue
        label = item.get("display_name")
        if not isinstance(label, str) or not label.isprintable() or len(label) > 160:
            label = identifier
        priority = item.get("priority")
        choices[identifier] = (priority if isinstance(priority, int) else 2**31, label.strip() or identifier)
    models = sorted(choices, key=lambda identifier: choices[identifier][0])[:MODEL_LIST_LIMIT]
    try:
        default_model = codex_provider().model
    except RuntimeError:
        default_model = ""
    return {
        "status": "ok", "models": models, "display_names": [choices[model][1] for model in models],
        "default_model": default_model, "count": len(models), "truncated": len(choices) > len(models),
    }


def list_member_models(
    home: Path | None, settings: dict[str, Any]
) -> dict[str, Any]:
    if not isinstance(settings, dict) or set(settings) - {"endpoint", "api_protocol", "api_key"}:
        raise ValueError("invalid_settings_fields")
    path = ContextPaths(home).root / "member.env"
    values = {**os.environ, **read_member_env(path)}
    protocol = settings_protocol(
        settings, values.get(PLUGIN_PREFIX + "API_PROTOCOL", "chat_completions")
    )
    if protocol == "codex_cli":
        if settings.get("endpoint") or settings.get("api_key"):
            raise ValueError("invalid_cli_settings")
        return list_codex_models()
    is_hub = protocol == "codemaker_hub"
    endpoint_value = settings.get(
        "endpoint", values.get(PLUGIN_PREFIX + "ENDPOINT") or ENDPOINT_DEFAULTS[protocol]
    )
    if isinstance(endpoint_value, str) and not endpoint_value.strip():
        endpoint_value = ENDPOINT_DEFAULTS[protocol]
    endpoint = validate_endpoint(endpoint_value)
    key = single_line(settings.get("api_key", ""), "api_key", 8192)
    if not is_hub:
        if not key:
            saved_endpoint = values.get(PLUGIN_PREFIX + "ENDPOINT", "").rstrip("/")
            if not saved_endpoint or endpoint != saved_endpoint:
                return {"status": "error", "reason": "model_list_api_key_required"}
            reference = values.get(PLUGIN_PREFIX + "API_KEY_ENV", API_KEY_NAME)
            key = values.get(reference, "").strip()
    for suffix in ("/chat/completions", "/responses", "/models"):
        if endpoint.endswith(suffix):
            endpoint = endpoint[:-len(suffix)]
            break
    if not is_hub and (not key or key.lower() in {"replace-with-your-api-key", "your-api-key"}):
        return {"status": "error", "reason": "model_list_api_key_required"}
    headers = {"Accept": "application/json"}
    if key and not is_hub:
        headers["Authorization"] = f"Bearer {key}"
    req = request.Request(
        endpoint + "/models",
        headers=headers,
        method="GET",
    )
    started = time.monotonic()
    try:
        opener = request.build_opener(NoModelListRedirect())
        with opener.open(req, timeout=MODEL_LIST_TIMEOUT_SECONDS) as response:
            data = read_json_response(
                response, timeout_seconds=MODEL_LIST_TIMEOUT_SECONDS,
                started_monotonic=started, max_bytes=1024 * 1024,
            )
    except HTTPError as error:
        if error.code in {401, 403}:
            reason = "model_list_unauthorized"
        elif error.code in {404, 405, 501}:
            reason = "model_list_unsupported"
        elif 300 <= error.code < 400:
            reason = "model_list_redirect"
        else:
            reason = "model_list_http_error"
        return {"status": "error", "reason": reason, "http_status": error.code}
    except TimeoutError:
        return {"status": "error", "reason": "model_list_timeout"}
    except URLError as error:
        reason = "model_list_timeout" if isinstance(error.reason, TimeoutError) else "model_list_network_error"
        return {"status": "error", "reason": reason}
    except (ValueError, UnicodeError):
        return {"status": "error", "reason": "model_list_invalid_response"}
    items = data.get("data")
    if not isinstance(items, list):
        return {"status": "error", "reason": "model_list_invalid_response"}
    models = set()
    for item in items:
        identifier = item.get("id") if isinstance(item, dict) else None
        if (
            isinstance(identifier, str) and 0 < len(identifier) <= 256 and identifier.strip()
            and not any(ord(character) < 32 or ord(character) == 127 for character in identifier)
            and (not key or key not in identifier)
        ):
            models.add(identifier.strip())
    if is_hub:
        rec_rank = {name.casefold(): idx for idx, name in enumerate(RECOMMENDED_CODEMAKER_HUB_MODELS)}
        ordered = sorted(
            models,
            key=lambda m: (
                2 if is_known_agent_only_model(m) else (0 if m.casefold() in rec_rank else 1),
                rec_rank.get(m.casefold(), 9999),
                m.lower(),
                m,
            ),
        )
        recommended = [m for m in ordered if m.casefold() in rec_rank]
        agent_only = [m for m in ordered if is_known_agent_only_model(m)]
        return {
            "status": "ok",
            "models": ordered[:MODEL_LIST_LIMIT],
            "recommended_models": recommended,
            "agent_only_models": agent_only,
            "default_model": recommended[0] if recommended else (ordered[0] if ordered else CODEMAKER_HUB_DEFAULT_MODEL),
            "count": min(len(ordered), MODEL_LIST_LIMIT),
            "truncated": len(ordered) > MODEL_LIST_LIMIT,
        }
    ordered = sorted(models, key=lambda model: (model.lower(), model))
    return {
        "status": "ok", "models": ordered[:MODEL_LIST_LIMIT],
        "count": min(len(ordered), MODEL_LIST_LIMIT), "truncated": len(ordered) > MODEL_LIST_LIMIT,
    }


def probe_http_inference(home: Path | None, settings: dict[str, Any]) -> dict[str, Any]:
    """Send one tiny strict structured-JSON test request against an HTTP protocol."""

    allowed = {"endpoint", "model", "api_protocol", "api_key"}
    if not isinstance(settings, dict) or set(settings) - allowed:
        raise ValueError("invalid_settings_fields")
    path = ContextPaths(home).root / "member.env"
    values = {**os.environ, **read_member_env(path)}
    protocol = settings_protocol(
        settings, values.get(PLUGIN_PREFIX + "API_PROTOCOL", "codemaker_hub")
    )
    if protocol == "codex_cli":
        return probe_cli_inference({})
    is_hub = protocol == "codemaker_hub"
    endpoint_value = settings.get(
        "endpoint",
        values.get(PLUGIN_PREFIX + "ENDPOINT") or ENDPOINT_DEFAULTS[protocol],
    )
    if isinstance(endpoint_value, str) and not endpoint_value.strip():
        endpoint_value = ENDPOINT_DEFAULTS[protocol]
    endpoint = validate_endpoint(endpoint_value)
    model_value = settings.get("model", "")
    model = single_line(model_value, "model", 256) if isinstance(model_value, str) and model_value.strip() else (
        values.get(PLUGIN_PREFIX + "MODEL", "").strip()
        or MODEL_DEFAULTS.get(protocol, "")
    )
    if not model:
        return {"status": "error", "reason": "model_required"}
    key = ""
    if not is_hub:
        key = single_line(settings.get("api_key", ""), "api_key", 8192)
        if not key:
            saved_endpoint = values.get(PLUGIN_PREFIX + "ENDPOINT", "").rstrip("/")
            if not saved_endpoint or endpoint != saved_endpoint:
                return {"status": "error", "reason": "api_key_required"}
            reference = values.get(PLUGIN_PREFIX + "API_KEY_ENV", API_KEY_NAME)
            key = values.get(reference, "").strip()
        if not key or key.lower() in {"replace-with-your-api-key", "your-api-key"}:
            return {"status": "error", "reason": "api_key_required"}

    schema = strict_object({"answer": string_schema()})
    raw_body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You are a concise calculator returning strict JSON only."},
            {"role": "user", "content": "Compute 17 + 25 and return answer as a decimal string."},
        ],
        "temperature": 0.0,
        "max_completion_tokens": 256,
        "response_format": strict_response_format("connection_probe", schema),
    }
    prepared = prepare_structured_body(endpoint, raw_body, protocol)
    url = structured_api_url(endpoint, protocol)
    req = request.Request(
        url,
        data=compact_json(prepared).encode("utf-8"),
        headers=http_llm_headers(key),
        method="POST",
    )
    started = time.monotonic()
    try:
        result = request_structured_json(
            req,
            prepared,
            25.0,
            task="http_connection_test",
            model=model,
            tier="fast",
            side="plugin",
            transport=protocol,
            expected_schema=schema if protocol == "codemaker_hub" else None,
        )
    except HTTPError as exc:
        if exc.code in {401, 403}:
            reason = "http_auth_failed"
        elif exc.code == 404:
            reason = "http_model_or_path_not_found"
        elif exc.code == 429:
            reason = "http_rate_limited"
        else:
            reason = f"http_error_{exc.code}"
        return {"status": "error", "reason": reason, "http_status": exc.code, "model": model}
    except TimeoutError:
        return {"status": "error", "reason": "http_timeout", "model": model}
    except URLError as exc:
        reason = (
            "codemaker_hub_unreachable"
            if is_hub
            else ("http_timeout" if isinstance(exc.reason, TimeoutError) else "http_network_error")
        )
        return {"status": "error", "reason": reason, "model": model}
    except StructuredOutputError as exc:
        code = str(exc)
        if code in {"provider_model_agent_only", "provider_model_agent_only_or_streaming_required"}:
            return {
                "status": "error",
                "reason": code,
                "model": model,
                "hint": "该模型受限于上游网关仅允许在 Agent 中调用，请改选 deepseek-flash、qwen3.8-flash、glm-5.3-flash 或 gemini-3.8-flash。",
            }
        return {"status": "error", "reason": code, "model": model}
    except Exception as exc:
        return {"status": "error", "reason": f"http_probe_failed:{type(exc).__name__}", "model": model}

    if str(result.get("answer", "")).strip() != "42":
        return {"status": "error", "reason": "http_invalid_output", "model": model}
    return {
        "status": "ok",
        "reason": "http_inference_ok",
        "api_protocol": protocol,
        "endpoint": endpoint,
        "model": model,
        "latency_ms": round((time.monotonic() - started) * 1000),
    }


def cli_model_id(value: Any) -> str:
    model = single_line(value, "cli_model", 128)
    if model and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*", model):
        raise ValueError("invalid_cli_model")
    return model


def probe_cli_inference(settings: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(settings, dict) or set(settings) - {"cli_model"}:
        raise ValueError("invalid_settings_fields")
    model = cli_model_id(settings.get("cli_model", ""))
    readiness = codex_cli_status()
    if readiness["status"] != "ok":
        return readiness
    started = time.monotonic()
    try:
        result = invoke_codex_cli_structured_json(
            task="cli_connection_test",
            messages=[{"role": "user", "content": "请计算 17 + 25，返回 JSON 对象，answer 字段使用十进制字符串。"}],
            schema=strict_object({"answer": string_schema()}),
            model=model,
            timeout_seconds=60,
        )
    except TimeoutError:
        return {"status": "error", "reason": "codex_cli_timeout"}
    except StructuredOutputError:
        return {"status": "error", "reason": "codex_cli_invalid_output"}
    except RuntimeError as error:
        reason = str(error)
        return {"status": "error", "reason": reason if re.fullmatch(r"codex_cli_[a-z0-9_]+", reason) else "codex_cli_failed"}
    if result.get("answer") != "42":
        return {"status": "error", "reason": "codex_cli_invalid_output"}
    return {
        **readiness, "reason": "codex_cli_inference_ok", "model": model or readiness["default_model"],
        "latency_ms": round((time.monotonic() - started) * 1000),
    }


def save_member_settings(
    home: Path | None, settings: dict[str, Any]
) -> dict[str, Any]:
    allowed = {"endpoint", "model", "enabled", "api_key", "clear_api_key", "api_protocol", "cli_model"}
    if not isinstance(settings, dict) or set(settings) - allowed:
        raise ValueError("invalid_settings_fields")
    updates: dict[str, str] = {}
    protocol = settings_protocol(settings, "chat_completions")
    cli = protocol == "codex_cli"
    is_hub = protocol == "codemaker_hub"
    if "cli_model" in settings and not cli:
        raise ValueError("invalid_cli_model")
    if cli:
        if {"endpoint", "api_key", "clear_api_key", "model"} & settings.keys():
            raise ValueError("invalid_cli_settings")
        updates[CLI_MODEL] = cli_model_id(settings.get("cli_model", ""))
    if "api_protocol" in settings:
        updates[PLUGIN_PREFIX + "API_PROTOCOL"] = protocol
    if "endpoint" in settings and not cli:
        raw_ep = settings["endpoint"]
        if is_hub and isinstance(raw_ep, str) and not raw_ep.strip():
            updates[PLUGIN_PREFIX + "ENDPOINT"] = CODEMAKER_HUB_DEFAULT_ENDPOINT
        else:
            updates[PLUGIN_PREFIX + "ENDPOINT"] = validate_endpoint(raw_ep)
    elif is_hub:
        updates[PLUGIN_PREFIX + "ENDPOINT"] = CODEMAKER_HUB_DEFAULT_ENDPOINT
    if "model" in settings and not cli:
        model = single_line(settings["model"], "model", 256)
        if not model:
            if is_hub:
                model = CODEMAKER_HUB_DEFAULT_MODEL
            else:
                raise ValueError("invalid_model")
        updates[PLUGIN_PREFIX + "MODEL"] = model
    elif is_hub:
        updates[PLUGIN_PREFIX + "MODEL"] = CODEMAKER_HUB_DEFAULT_MODEL
    if "enabled" in settings:
        enabled = single_line(settings["enabled"], "enabled", 16).lower()
        if enabled not in {"auto", "true", "false"}:
            raise ValueError("invalid_enabled")
        updates[PLUGIN_PREFIX + "ENABLED"] = enabled
    clear = settings.get("clear_api_key", False)
    if not isinstance(clear, bool):
        raise ValueError("invalid_clear_api_key")
    key = single_line(settings.get("api_key", ""), "api_key", 8192)
    if clear and key:
        raise ValueError("conflicting_api_key_update")
    if clear or key:
        updates[API_KEY_NAME] = "" if clear else key
        updates[PLUGIN_PREFIX + "API_KEY_ENV"] = API_KEY_NAME
    if cli:
        readiness = codex_cli_status()
        if readiness["status"] != "ok":
            return readiness
    path = ContextPaths(home).root / "member.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    with process_file_lock(path.parent / "member-settings.lock", timeout=5):
        original = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        values = read_member_env(path)
        previous = values.get(PLUGIN_PREFIX + "API_PROTOCOL", "chat_completions")
        if cli and previous != "codex_cli":
            updates[HTTP_PROTOCOL] = previous
        if (PLUGIN_PREFIX + "ENDPOINT") in updates and not cli:
            original_endpoint = values.get(PLUGIN_PREFIX + "ENDPOINT", "").rstrip("/")
            if original_endpoint != updates[PLUGIN_PREFIX + "ENDPOINT"]:
                if (
                    not is_hub
                    and not key
                    and not clear
                    and values.get(values.get(PLUGIN_PREFIX + "API_KEY_ENV", API_KEY_NAME))
                ):
                    raise ValueError("invalid_endpoint_key_required")
            if original_endpoint and original_endpoint != updates[PLUGIN_PREFIX + "ENDPOINT"]:
                updates[PLUGIN_PREFIX + "FAST_MODEL"] = ""
                updates["SHARED_CONTEXT_USER_DISTILLATION_DEEP_MODEL"] = ""
        if all(values.get(name) == value for name, value in updates.items()):
            return {**member_settings_status(home), "changed": False}
        replaced = set(updates)
        reference = values.get(PLUGIN_PREFIX + "API_KEY_ENV", "")
        if (
            API_KEY_NAME in updates and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", reference)
            and not reference.startswith("SHARED_CONTEXT_CENTRAL_")
        ):
            replaced.add(reference)
        lines = [
            line for line in original.splitlines()
            if line.split("=", 1)[0].strip() not in replaced
            or line.lstrip().startswith("#")
        ]
        lines.extend(
            f"{name}={json.dumps(value, ensure_ascii=False)}"
            for name, value in sorted(updates.items())
        )
        content = "\n".join(lines) + "\n"
        handle, temporary = tempfile.mkstemp(prefix=".member-env-", dir=path.parent)
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return {**member_settings_status(home), "changed": True}


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["show", "set", "models", "check-cli", "test-cli", "check-hub", "test-api"])
    parser.add_argument("--home", type=Path)
    args = parser.parse_args(arguments)
    try:
        if args.action == "show":
            result = member_settings_status(args.home)
        elif args.action == "check-cli":
            result = codex_cli_status()
        elif args.action == "check-hub":
            result = codemaker_hub_status()
        else:
            raw = sys.stdin.read(65537)
            if len(raw) > 65536:
                raise ValueError("settings_request_too_large")
            try:
                settings = json.loads(raw or "{}") if args.action in {"models", "test-cli", "test-api"} else json.loads(raw)
            except ValueError:
                raise ValueError("invalid_settings_json") from None
            if args.action == "models":
                result = list_member_models(args.home, settings)
            elif args.action == "test-cli":
                from .contracts.llm_usage import configure_usage_home

                if args.home:
                    configure_usage_home(ContextPaths(args.home).root)
                    os.environ["SHARED_CONTEXT_HOME"] = str(args.home)
                result = probe_cli_inference(settings)
            elif args.action == "test-api":
                from .contracts.llm_usage import configure_usage_home

                if args.home:
                    configure_usage_home(ContextPaths(args.home).root)
                    os.environ["SHARED_CONTEXT_HOME"] = str(args.home)
                result = probe_http_inference(args.home, settings)
            else:
                result = save_member_settings(args.home, settings)
    except ValueError as error:
        result = {"status": "error", "reason": str(error) if str(error).startswith(
            ("invalid_", "conflicting_", "settings_request_")
        ) else "invalid_settings_request"}
    except (OSError, RuntimeError, TimeoutError):
        result = {"status": "error", "reason": "member_settings_unavailable"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
