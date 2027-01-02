from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
from contextlib import closing

from ..contracts.governance import AuthenticatedPrincipal, EndpointCredentialRegistry
from ..contracts.identity import validate_user_id
from ..contracts.work_media import MEDIA_DOWNLOAD_PATH


WEB_READ_PATHS = frozenset({
    "/projects/list", "/web/resources", "/read-through-slice",
    "/generated/read", "/generated/design-member/resolve",
    "/playbooks/list", "/playbooks/search", "/playbooks/read",
    "/designs/list", "/designs/search", "/designs/read",
    "/web/inbox", "/web/inbox/status", "/web/inbox/archive", "/web/inbox/launch-cli", "/web/feedback", "/web/methods/action", "/web/design/action", "/web/diagnostics",
    "/web/conflicts/files", "/web/conflicts/files/mutate",
    "/work-intents/read", MEDIA_DOWNLOAD_PATH, "/web/logout", "/web/register",
})


def password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**15, r=8, p=3,
                          maxmem=64 * 1024 * 1024, dklen=32)


class WebAccess:
    def __init__(self, credentials: EndpointCredentialRegistry, endpoint_lookup):
        self.credentials = credentials
        self.endpoint_lookup = endpoint_lookup
        self.lock = threading.Lock()
        self.codes = {}
        self.challenges = {}
        self.sessions = {}
        self.failed_logins = {}
        self.password_slots = threading.BoundedSemaphore(3)
        self.dummy_salt = secrets.token_bytes(16)

    def account_db(self):
        path = self.credentials.paths.team_root / "web-accounts.sqlite3"
        db = sqlite3.connect(path, timeout=5)
        db.execute(
            "CREATE TABLE IF NOT EXISTS accounts ("
            "user_id TEXT PRIMARY KEY, team_id TEXT NOT NULL, endpoint_id TEXT NOT NULL, "
            "salt BLOB NOT NULL, scrypt_v1 BLOB NOT NULL)"
        )
        return db

    def account(self, user_id):
        with closing(self.account_db()) as db:
            return db.execute(
                "SELECT team_id, endpoint_id, salt, scrypt_v1 FROM accounts WHERE user_id=?",
                (user_id,),
            ).fetchone()

    def register(self, principal: AuthenticatedPrincipal, user_id, password):
        if not isinstance(user_id, str) or validate_user_id(user_id) != principal.user_id:
            raise PermissionError("web_member_mismatch")
        if not isinstance(password, str) or not 10 <= len(password) <= 128 or not password.strip():
            raise ValueError("invalid_web_password")
        if not self.password_slots.acquire(blocking=False):
            raise PermissionError("web_login_busy")
        try:
            salt = secrets.token_bytes(16)
            digest = password_digest(password, salt)
            with closing(self.account_db()) as db, db:
                result = db.execute(
                    "INSERT INTO accounts VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO NOTHING",
                    (principal.user_id, principal.team_id, principal.endpoint_id, salt, digest),
                )
                if result.rowcount != 1:
                    return {"status": "already_registered"}
        finally:
            self.password_slots.release()
        return {"status": "ok"}

    def password_login(self, user_id, password):
        if not isinstance(user_id, str) or not isinstance(password, str) or not 1 <= len(password) <= 128:
            raise PermissionError("invalid_web_login")
        user_id = validate_user_id(user_id)
        now = time.monotonic()
        with self.lock:
            self.failed_logins = {key: value for key, value in self.failed_logins.items() if value[0] > now}
            until, attempts = self.failed_logins.get(user_id, (now + 60, 0))
            if attempts >= 6 or not self.password_slots.acquire(blocking=False):
                raise PermissionError("web_login_busy")
            self.failed_logins[user_id] = (until, attempts + 1)
        try:
            account = self.account(user_id)
            digest = password_digest(password, account[2] if account else self.dummy_salt)
            if not hmac.compare_digest(digest, account[3] if account else bytes(32)) or not account:
                raise PermissionError("invalid_web_login")
            principal = self.credentials.principal_for_registered_endpoint(account[1])
            if (principal.team_id, principal.user_id) != (account[0], user_id):
                raise PermissionError("invalid_web_login")
            with self.lock:
                self.failed_logins.pop(user_id, None)
                return self._session(principal)
        finally:
            self.password_slots.release()

    def _session(self, principal):
        now = time.monotonic()
        self.sessions = {key: value for key, value in self.sessions.items() if value[0] > now}
        token = secrets.token_urlsafe(32)
        self.sessions[token] = now + 3600, principal.endpoint_id
        return {"status": "ok", "session": token, "user_id": principal.user_id, "expires_in": 3600}

    def issue(self, principal: AuthenticatedPrincipal) -> dict:
        with self.lock:
            now = time.monotonic()
            self.codes = {code: value for code, value in self.codes.items()
                          if value[0] > now and value[1] != principal.endpoint_id}
            code = secrets.token_urlsafe(18)
            self.codes[code] = now + 120, principal.endpoint_id
        return {"status": "ok", "code": code, "expires_in": 120}

    def challenge(self, endpoint_id):
        if not isinstance(endpoint_id, str) or not 1 <= len(endpoint_id) <= 192:
            raise ValueError("invalid_web_device")
        nonce = secrets.token_urlsafe(24)
        with self.lock:
            now = time.monotonic()
            self.challenges = {key: value for key, value in self.challenges.items() if value[0] > now}
            if len(self.challenges) >= 512:
                raise PermissionError("web_challenge_limit")
            self.challenges[nonce] = now + 120, endpoint_id
        return {"status": "ok", "nonce": nonce}

    def exchange(self, code: str) -> dict:
        with self.lock:
            nonce, separator, proof = code.partition(".")
            pending = self.challenges if separator else self.codes
            expires, endpoint = pending.pop(nonce, (0, ""))
            now = time.monotonic()
            if expires <= now:
                raise PermissionError("invalid_web_code")
            if separator:
                record = self.endpoint_lookup(endpoint) or {}
                secret = str(record.get("token", ""))
                message = f"shared-context-web-login.v1\n{endpoint}\n{nonce}".encode()
                expected = hmac.digest(secret.encode(), message, "sha256").hex()
                if not secret or not proof.isascii() or not hmac.compare_digest(proof, expected):
                    raise PermissionError("invalid_web_code")
                principal = self.credentials.authenticate(endpoint, secret)
            else:
                principal = self.credentials.principal_for_registered_endpoint(endpoint)
            grant = self._session(principal)
        grant["registered"] = self.account(principal.user_id) is not None
        return grant

    def authenticate(self, path: str, token: str) -> AuthenticatedPrincipal:
        if path not in WEB_READ_PATHS:
            raise PermissionError("web_read_only")
        with self.lock:
            expires, endpoint = self.sessions.get(token, (0, ""))
            if path == "/web/logout" or expires <= time.monotonic():
                self.sessions.pop(token, None)
            if expires <= time.monotonic():
                raise PermissionError("web_session_expired")
        return self.credentials.principal_for_registered_endpoint(endpoint)

    def migrate_user(self, old_user_id: str, new_user_id: str) -> int:
        old_id = str(old_user_id or "").strip()
        new_id = str(new_user_id or "").strip()
        if not old_id or not new_id or old_id == new_id:
            return 0
        with self.lock:
            with closing(self.account_db()) as db, db:
                row = db.execute(
                    "SELECT team_id, endpoint_id, salt, scrypt_v1 FROM accounts WHERE user_id=?",
                    (old_id,),
                ).fetchone()
                if row is None:
                    return 0
                db.execute(
                    "INSERT OR REPLACE INTO accounts VALUES (?, ?, ?, ?, ?)",
                    (new_id, row[0], row[1], row[2], row[3]),
                )
                db.execute("DELETE FROM accounts WHERE user_id=?", (old_id,))
                return 1
