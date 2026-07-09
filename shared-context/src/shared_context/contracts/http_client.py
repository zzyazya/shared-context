from __future__ import annotations

import json
from typing import Any
from urllib.request import Request, urlopen

from .auth import bearer_header


def post_json(url: str, payload: dict[str, Any], token: str = "", timeout: float = 10.0) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8", **(bearer_header(token) if token else {})}
    request = Request(url, data=data, headers=headers, method="POST")
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def get_json(url: str, token: str = "", timeout: float = 10.0) -> dict[str, Any]:
    request = Request(url, headers=bearer_header(token) if token else {}, method="GET")
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))

