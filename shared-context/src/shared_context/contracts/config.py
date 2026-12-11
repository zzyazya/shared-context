from __future__ import annotations

import json
import os
import socket
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .paths import ContextPaths
from .storage import JsonStore

PROJECT_CONFIG_NAME = "shared-context.config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "central": {
        "enabled": False,
        "url": "",
        "token": "",
    },
    "owner_endpoint": {
        "auto_register": True,
        "url": "",
        "token": "",
        "host": "0.0.0.0",
        "port": 8765,
        "advertise_host": "auto",
    },
    "llm_budget": {
        "enabled": False,
        "endpoint_daily_calls": 128,
        "workspace_daily_calls": 48,
        "endpoint_explicit_reserved_calls": 16,
        "workspace_explicit_reserved_calls": 8,
        "route1_calls_per_pass": 8,
        "user_daily_calls": 32,
        "user_daily_input_tokens": 320_000,
        "user_daily_output_tokens": 80_000,
        "user_triage_calls_per_cycle": 2,
        "user_deep_calls_per_cycle": 2,
        "user_input_tokens_per_cycle": 96_000,
        "user_output_tokens_per_cycle": 12_000,
        "explicit_owner_daily_calls": 8,
        "explicit_owner_daily_input_tokens": 320_000,
        "explicit_owner_daily_output_tokens": 32_000,
        "central_user_daily_calls": 32,
        "central_user_daily_input_tokens": 320_000,
        "central_user_daily_output_tokens": 80_000,
    },
}


LLM_BUDGET_ENV_FIELDS: dict[str, tuple[str, int | bool]] = {
    "enabled": ("SHARED_CONTEXT_LLM_BUDGET_ENABLED", False),
    "endpoint_daily_calls": ("SHARED_CONTEXT_ENDPOINT_LLM_CALLS_PER_DAY", 128),
    "workspace_daily_calls": ("SHARED_CONTEXT_WORKSPACE_LLM_CALLS_PER_DAY", 48),
    "endpoint_explicit_reserved_calls": (
        "SHARED_CONTEXT_ENDPOINT_EXPLICIT_LLM_CALLS_RESERVED_PER_DAY",
        16,
    ),
    "workspace_explicit_reserved_calls": (
        "SHARED_CONTEXT_WORKSPACE_EXPLICIT_LLM_CALLS_RESERVED_PER_DAY",
        8,
    ),
    "route1_calls_per_pass": (
        "SHARED_CONTEXT_ROUTE1_LLM_ATTEMPTS_PER_PASS",
        8,
    ),
    "user_daily_calls": ("SHARED_CONTEXT_USER_DISTILLATION_DAILY_CALLS", 32),
    "user_daily_input_tokens": (
        "SHARED_CONTEXT_USER_DISTILLATION_DAILY_INPUT_TOKENS",
        320_000,
    ),
    "user_daily_output_tokens": (
        "SHARED_CONTEXT_USER_DISTILLATION_DAILY_OUTPUT_TOKENS",
        80_000,
    ),
    "user_triage_calls_per_cycle": (
        "SHARED_CONTEXT_USER_DISTILLATION_TRIAGE_CALLS_PER_CYCLE",
        2,
    ),
    "user_deep_calls_per_cycle": (
        "SHARED_CONTEXT_USER_DISTILLATION_DEEP_CALLS_PER_CYCLE",
        2,
    ),
    "user_input_tokens_per_cycle": (
        "SHARED_CONTEXT_USER_DISTILLATION_INPUT_TOKENS_PER_CYCLE",
        96_000,
    ),
    "user_output_tokens_per_cycle": (
        "SHARED_CONTEXT_USER_DISTILLATION_OUTPUT_TOKENS_PER_CYCLE",
        12_000,
    ),
    "explicit_owner_daily_calls": (
        "SHARED_CONTEXT_USER_DISTILLATION_EXPLICIT_OWNER_CALLS_PER_DAY",
        8,
    ),
    "explicit_owner_daily_input_tokens": (
        "SHARED_CONTEXT_USER_DISTILLATION_EXPLICIT_OWNER_DAILY_INPUT_TOKENS",
        320_000,
    ),
    "explicit_owner_daily_output_tokens": (
        "SHARED_CONTEXT_USER_DISTILLATION_EXPLICIT_OWNER_DAILY_OUTPUT_TOKENS",
        32_000,
    ),
    "central_user_daily_calls": ("SHARED_CONTEXT_CENTRAL_USER_DAILY_CALLS", 32),
    "central_user_daily_input_tokens": (
        "SHARED_CONTEXT_CENTRAL_USER_DAILY_INPUT_TOKENS",
        320_000,
    ),
    "central_user_daily_output_tokens": (
        "SHARED_CONTEXT_CENTRAL_USER_DAILY_OUTPUT_TOKENS",
        80_000,
    ),
}


def project_root_from_module() -> Path:
    from ..runtime_launch import distribution_root

    return distribution_root()


def project_config_path(project_root: Path | None = None) -> Path:
    return (project_root or project_root_from_module()).resolve() / PROJECT_CONFIG_NAME


def load_project_config(project_root: Path | None = None) -> dict[str, Any]:
    path = project_config_path(project_root)
    if not path.exists():
        return deepcopy(DEFAULT_CONFIG)
    return merge_config(DEFAULT_CONFIG, read_json(path))


def load_local_config(paths: ContextPaths) -> dict[str, Any]:
    if not paths.config.exists():
        return deepcopy(DEFAULT_CONFIG)
    return merge_config(DEFAULT_CONFIG, read_json(paths.config))


def load_runtime_config(paths: ContextPaths) -> dict[str, Any]:
    config = load_local_config(paths)
    central_url = os.environ.get("SHARED_CONTEXT_BROKER_URL", "").strip()
    central_token = os.environ.get("SHARED_CONTEXT_BROKER_TOKEN", "").strip()
    owner_url = os.environ.get("SHARED_CONTEXT_OWNER_URL", "").strip()
    owner_token = os.environ.get("SHARED_CONTEXT_OWNER_TOKEN", "").strip()
    if central_url:
        config["central"]["enabled"] = True
        config["central"]["url"] = central_url
    if central_token:
        config["central"]["token"] = central_token
    if owner_url:
        config["owner_endpoint"]["url"] = owner_url
    if owner_token:
        config["owner_endpoint"]["token"] = owner_token
    budget = dict(config["llm_budget"])
    for field_name, (env_name, _default) in LLM_BUDGET_ENV_FIELDS.items():
        raw = os.environ.get(env_name)
        if raw is None:
            continue
        if field_name == "enabled":
            budget[field_name] = parse_env_bool(raw, env_name)
        else:
            try:
                value = int(raw)
            except ValueError as exc:
                raise ValueError(f"{env_name}_integer_required") from exc
            if value < 0:
                raise ValueError(f"{env_name}_non_negative_required")
            budget[field_name] = value
    config["llm_budget"] = validate_llm_budget_config(budget)
    return config


def parse_env_bool(raw: str, env_name: str) -> bool:
    normalized = str(raw).strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{env_name}_boolean_required")


def validate_llm_budget_config(value: dict[str, Any]) -> dict[str, Any]:
    budget = merge_config(DEFAULT_CONFIG["llm_budget"], value, _path="config.llm_budget")
    for field_name, field_value in budget.items():
        if field_name == "enabled":
            continue
        if int(field_value) < 0:
            raise ValueError(f"config.llm_budget.{field_name}_non_negative_required")
    if budget["enabled"]:
        for field_name, field_value in budget.items():
            if field_name == "enabled" or field_name.endswith("reserved_calls"):
                continue
            if int(field_value) < 1:
                raise ValueError(
                    f"config.llm_budget.{field_name}_positive_required_when_enabled"
                )
        if budget["workspace_daily_calls"] > budget["endpoint_daily_calls"]:
            raise ValueError(
                "config.llm_budget.workspace_daily_calls_exceeds_endpoint"
            )
        if (
            budget["endpoint_explicit_reserved_calls"]
            >= budget["endpoint_daily_calls"]
        ):
            raise ValueError(
                "config.llm_budget.endpoint_explicit_reserved_calls_must_be_below_daily_calls"
            )
        if (
            budget["workspace_explicit_reserved_calls"]
            >= budget["workspace_daily_calls"]
        ):
            raise ValueError(
                "config.llm_budget.workspace_explicit_reserved_calls_must_be_below_daily_calls"
            )
    return budget


def llm_budget_config(config: dict[str, Any]) -> dict[str, Any]:
    return validate_llm_budget_config(dict(config.get("llm_budget", {})))


def update_local_llm_budget_config(
    paths: ContextPaths,
    *,
    enabled: bool,
    overrides: dict[str, int] | None = None,
) -> dict[str, Any]:
    config = load_local_config(paths)
    budget = dict(config["llm_budget"])
    budget["enabled"] = bool(enabled)
    for field_name, field_value in dict(overrides or {}).items():
        if field_name not in DEFAULT_CONFIG["llm_budget"] or field_name == "enabled":
            raise ValueError(f"config.llm_budget.{field_name}_unknown")
        budget[field_name] = int(field_value)
    changed = set(overrides or {})
    if (
        "endpoint_daily_calls" in changed
        and "workspace_daily_calls" not in changed
    ):
        budget["workspace_daily_calls"] = min(
            int(budget["workspace_daily_calls"]),
            int(budget["endpoint_daily_calls"]),
        )
    for daily_field, reserve_field in (
        ("endpoint_daily_calls", "endpoint_explicit_reserved_calls"),
        ("workspace_daily_calls", "workspace_explicit_reserved_calls"),
    ):
        if daily_field in changed and reserve_field not in changed:
            budget[reserve_field] = min(
                int(budget[reserve_field]),
                max(0, int(budget[daily_field]) - 1),
            )
    config["llm_budget"] = validate_llm_budget_config(budget)
    store = JsonStore(paths)
    with store.lock():
        store.write_json(paths.config, config)
    return config


def ensure_local_config(
    paths: ContextPaths,
    project_root: Path | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    project_config = load_project_config(project_root)
    store = JsonStore(paths)
    if paths.config.exists() and not overwrite:
        existing = load_local_config(paths)
        merged = merge_config(project_config, existing)
    else:
        merged = project_config
    with store.lock():
        store.write_json(paths.config, merged)
    return merged


def broker_url(config: dict[str, Any]) -> str:
    central = config.get("central", {})
    if not central.get("enabled", False):
        return ""
    return str(central.get("url", "")).strip().rstrip("/")


def broker_token(config: dict[str, Any]) -> str:
    return str(config.get("central", {}).get("token", "")).strip()


def owner_endpoint_url(config: dict[str, Any], central_url: str = "") -> str:
    owner = config.get("owner_endpoint", {})
    explicit = str(owner.get("url", "")).strip().rstrip("/")
    if explicit:
        return explicit
    if not owner.get("auto_register", True):
        return ""
    if not central_url:
        return ""
    host = owner_advertise_host(config, central_url)
    if not host:
        return ""
    port = int(owner.get("port", 8765) or 8765)
    return f"http://{host}:{port}"


def owner_endpoint_token(config: dict[str, Any]) -> str:
    return str(config.get("owner_endpoint", {}).get("token", "")).strip()


def owner_advertise_host(config: dict[str, Any], central_url: str = "") -> str:
    owner = config.get("owner_endpoint", {})
    configured = str(owner.get("advertise_host", "auto")).strip()
    if configured and configured != "auto":
        return configured
    central_host = urlparse(central_url).hostname or ""
    if central_host in {"127.0.0.1", "localhost", "::1"}:
        return "127.0.0.1"
    routed_host = routed_local_ip_for(central_url)
    if routed_host:
        return routed_host
    hostname = socket.getfqdn() or socket.gethostname()
    if hostname and hostname not in {"localhost", "localhost.localdomain"}:
        return hostname
    return socket.gethostname()


def routed_local_ip_for(url: str) -> str:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if not host or host in {"127.0.0.1", "localhost", "::1"}:
        return ""
    port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_DGRAM)
    try:
        sock.connect((host, port))
        address = sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()
    if not address or address.startswith("127.") or address == "::1":
        return ""
    return address


def merge_config(
    base: dict[str, Any],
    override: dict[str, Any],
    *,
    _path: str = "config",
) -> dict[str, Any]:
    if not isinstance(override, dict):
        raise ValueError(f"{_path}_object_required")
    unknown = sorted(set(override) - set(base))
    if unknown:
        raise ValueError(
            f"{_path}_unknown_fields:{','.join(unknown)}"
        )
    merged = deepcopy(base)
    for key, value in override.items():
        expected = merged[key]
        field_path = f"{_path}.{key}"
        if isinstance(expected, dict):
            if not isinstance(value, dict):
                raise ValueError(f"{field_path}_object_required")
            merged[key] = merge_config(
                expected,
                value,
                _path=field_path,
            )
        else:
            if type(value) is not type(expected):
                raise ValueError(f"{field_path}_type_invalid")
            merged[key] = value
    if _path == "config" and merged.get("version") != 1:
        raise ValueError("config_version_invalid")
    return merged


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def public_config(config: dict[str, Any]) -> dict[str, Any]:
    copied = deepcopy(config)
    if copied.get("central", {}).get("token"):
        copied["central"]["token"] = "***"
    if copied.get("owner_endpoint", {}).get("token"):
        copied["owner_endpoint"]["token"] = "***"
    return copied
