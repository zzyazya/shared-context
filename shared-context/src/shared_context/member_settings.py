from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from .contracts.http_client import read_json_response
from .contracts.paths import ContextPaths
from .contracts.storage import process_file_lock
from .contracts.structured_outputs import LLM_API_PROTOCOLS

PLUGIN_PREFIX = "SHARED_CONTEXT_PLUGIN_LLM_"
API_KEY_NAME = PLUGIN_PREFIX + "API_KEY"
ENDPOINT_DEFAULTS = {
    "chat_completions": "https://api.openai.com/v1",
    "responses": "http://127.0.0.1:15721/v1",
}
MODEL_LIST_TIMEOUT_SECONDS = 8.0
MODEL_LIST_LIMIT = 2000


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
        if name.startswith(PLUGIN_PREFIX) or name == reference
    }


def member_settings_status(home: Path | None = None) -> dict[str, Any]:
    path = ContextPaths(home).root / "member.env"
    values = {**os.environ, **read_member_env(path)}
    reference = values.get(PLUGIN_PREFIX + "API_KEY_ENV", API_KEY_NAME)
    key = values.get(reference, "").strip()
    return {
        "status": "ok",
        "settings_path": str(path),
        "endpoint": values.get(PLUGIN_PREFIX + "ENDPOINT", ""),
        "model": values.get(PLUGIN_PREFIX + "MODEL", ""),
        "api_protocol": values.get(PLUGIN_PREFIX + "API_PROTOCOL", "chat_completions"),
        "endpoint_defaults": dict(ENDPOINT_DEFAULTS),
        "enabled": values.get(PLUGIN_PREFIX + "ENABLED", "auto"),
        "api_key_present": bool(key) and key.lower() not in {
            "replace-with-your-api-key", "your-api-key",
        },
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


def list_member_models(
    home: Path | None, settings: dict[str, Any]
) -> dict[str, Any]:
    if not isinstance(settings, dict) or set(settings) - {"endpoint", "api_protocol", "api_key"}:
        raise ValueError("invalid_settings_fields")
    path = ContextPaths(home).root / "member.env"
    values = {**os.environ, **read_member_env(path)}
    protocol = single_line(
        settings.get("api_protocol", values.get(PLUGIN_PREFIX + "API_PROTOCOL", "chat_completions")),
        "api_protocol", 32,
    )
    if protocol not in LLM_API_PROTOCOLS:
        raise ValueError("invalid_api_protocol")
    endpoint_value = settings.get(
        "endpoint", values.get(PLUGIN_PREFIX + "ENDPOINT") or ENDPOINT_DEFAULTS[protocol]
    )
    if isinstance(endpoint_value, str) and not endpoint_value.strip():
        endpoint_value = ENDPOINT_DEFAULTS[protocol]
    endpoint = validate_endpoint(endpoint_value)
    for suffix in ("/chat/completions", "/responses", "/models"):
        if endpoint.endswith(suffix):
            endpoint = endpoint[:-len(suffix)]
            break
    reference = values.get(PLUGIN_PREFIX + "API_KEY_ENV", API_KEY_NAME)
    key = single_line(settings.get("api_key", ""), "api_key", 8192) or values.get(reference, "").strip()
    if not key or key.lower() in {"replace-with-your-api-key", "your-api-key"}:
        return {"status": "error", "reason": "model_list_api_key_required"}
    req = request.Request(
        endpoint + "/models", headers={"Accept": "application/json", "Authorization": f"Bearer {key}"},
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
            and key not in identifier
        ):
            models.add(identifier.strip())
    ordered = sorted(models, key=lambda model: (model.lower(), model))
    return {
        "status": "ok", "models": ordered[:MODEL_LIST_LIMIT],
        "count": min(len(ordered), MODEL_LIST_LIMIT), "truncated": len(ordered) > MODEL_LIST_LIMIT,
    }


def save_member_settings(
    home: Path | None, settings: dict[str, Any]
) -> dict[str, Any]:
    allowed = {"endpoint", "model", "enabled", "api_key", "clear_api_key", "api_protocol"}
    if not isinstance(settings, dict) or set(settings) - allowed:
        raise ValueError("invalid_settings_fields")
    updates: dict[str, str] = {}
    if "api_protocol" in settings:
        protocol = single_line(settings["api_protocol"], "api_protocol", 32)
        if protocol not in LLM_API_PROTOCOLS:
            raise ValueError("invalid_api_protocol")
        updates[PLUGIN_PREFIX + "API_PROTOCOL"] = protocol
    if "endpoint" in settings:
        updates[PLUGIN_PREFIX + "ENDPOINT"] = validate_endpoint(settings["endpoint"])
    if "model" in settings:
        model = single_line(settings["model"], "model", 256)
        if not model:
            raise ValueError("invalid_model")
        updates[PLUGIN_PREFIX + "MODEL"] = model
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
    path = ContextPaths(home).root / "member.env"
    path.parent.mkdir(parents=True, exist_ok=True)
    with process_file_lock(path.parent / "member-settings.lock", timeout=5):
        original = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        values = read_member_env(path)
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
    parser.add_argument("action", choices=["show", "set", "models"])
    parser.add_argument("--home", type=Path)
    args = parser.parse_args(arguments)
    try:
        if args.action == "show":
            result = member_settings_status(args.home)
        else:
            raw = sys.stdin.read(65537)
            if len(raw) > 65536:
                raise ValueError("settings_request_too_large")
            try:
                settings = json.loads(raw or "{}") if args.action == "models" else json.loads(raw)
            except ValueError:
                raise ValueError("invalid_settings_json") from None
            result = (
                list_member_models(args.home, settings) if args.action == "models"
                else save_member_settings(args.home, settings)
            )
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
