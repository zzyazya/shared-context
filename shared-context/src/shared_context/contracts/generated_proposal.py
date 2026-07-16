from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .utils import sha256_text


def generated_proposal_payload_hash(value: Mapping[str, Any]) -> str:
    """Hash the one immutable Generated proposal transport payload."""

    material = {
        key: item
        for key, item in value.items()
        if key not in {"proposal_payload_hash", "submitted_at"}
    }
    return sha256_text(
        json.dumps(
            material,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


__all__ = ["generated_proposal_payload_hash"]
