"""Single-use encrypted password submissions for the HTTP LAN trial."""

import base64
import json
from pathlib import Path
import secrets
import threading
import time

from nacl.exceptions import CryptoError
from nacl.public import Box, PrivateKey, PublicKey

if __package__:
    from .broker import LoginRequired, LoginThrottled
else:
    from broker import LoginRequired, LoginThrottled


class TrialBox:
    def __init__(self):
        self.script = (Path(__file__).parent / "node_modules/tweetnacl/nacl-fast.min.js").read_bytes()
        self.pending = {}
        self.lock = threading.Lock()

    def issue(self, address):
        now = time.monotonic()
        with self.lock:
            self.pending = {key: entry for key, entry in self.pending.items() if entry[0] > now}
            if len(self.pending) >= 256:
                raise LoginThrottled
            private = PrivateKey.generate()
            nonce = secrets.token_bytes(Box.NONCE_SIZE)
            ticket = base64.b64encode(nonce).decode()
            self.pending[ticket] = (now + 30, address, private)
        return {"nonce": ticket, "public_key": base64.b64encode(bytes(private.public_key)).decode()}

    def open(self, address, path, body):
        try:
            ticket = body["nonce"]
            with self.lock:
                expires, sender, private = self.pending.pop(ticket)
            if expires <= time.monotonic() or sender != address:
                raise LoginRequired
            public = PublicKey(base64.b64decode(body["public_key"], validate=True))
            ciphertext = base64.b64decode(body["ciphertext"], validate=True)
            data = json.loads(Box(private, public).decrypt(ciphertext, base64.b64decode(ticket)))
            if data.pop("path") != path:
                raise LoginRequired
            return data
        except (CryptoError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise LoginRequired from error
