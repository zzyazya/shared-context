from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path

from .paths import ContextPaths
from .storage import JsonStore


class AuthManager:
    def __init__(self, paths: ContextPaths):
        self.paths = paths
        self.store = JsonStore(paths)
        self.auth_file = self.paths.root / "auth.json"

    def get_or_create_token(self) -> str:
        env_token = os.environ.get("SHARED_CONTEXT_HTTP_TOKEN", "").strip()
        if env_token:
            return env_token
        with self.store.lock():
            data = self.store.read_json(self.auth_file, {})
            token = str(data.get("token", "")).strip()
            if token:
                return token
            token = secrets.token_urlsafe(32)
            self.store.write_json(self.auth_file, {"token": token})
        return token

    def verify_header(self, header_value: str) -> bool:
        token = self.get_or_create_token()
        expected = f"Bearer {token}"
        return hmac.compare_digest(header_value.strip(), expected)


def bearer_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def token_from_path(root: Path) -> str:
    return AuthManager(ContextPaths(root)).get_or_create_token()
