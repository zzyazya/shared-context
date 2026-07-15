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
        "enrollment_credential": "",
        "host": "0.0.0.0",
        "port": 8765,
        "advertise_host": "auto",
    },
}


def project_root_from_module() -> Path:
    return Path(__file__).resolve().parents[3]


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
    owner_enrollment_credential = os.environ.get(
        "SHARED_CONTEXT_OWNER_ENROLLMENT_CREDENTIAL", ""
    ).strip()
    if central_url:
        config["central"]["enabled"] = True
        config["central"]["url"] = central_url
    if central_token:
        config["central"]["token"] = central_token
    if owner_url:
        config["owner_endpoint"]["url"] = owner_url
    if owner_token:
        config["owner_endpoint"]["token"] = owner_token
    if owner_enrollment_credential:
        config["owner_endpoint"]["enrollment_credential"] = (
            owner_enrollment_credential
        )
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


def owner_endpoint_enrollment_credential(config: dict[str, Any]) -> str:
    return str(
        config.get("owner_endpoint", {}).get("enrollment_credential", "")
    ).strip()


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
    if copied.get("owner_endpoint", {}).get("enrollment_credential"):
        copied["owner_endpoint"]["enrollment_credential"] = "***"
    return copied
