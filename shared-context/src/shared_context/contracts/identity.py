from __future__ import annotations

import re

USER_ID_PATTERN = re.compile(r"^gz\d{4}$")


class IdentityError(ValueError):
    pass


def normalize_user_id(user_id: str) -> str:
    return user_id.strip().lower()


def validate_user_id(user_id: str) -> str:
    normalized = normalize_user_id(user_id)
    if not normalized:
        raise IdentityError("user_id_required")
    if not USER_ID_PATTERN.match(normalized):
        raise IdentityError(
            "user_id 必须为 gz 加 4 位数字，例如 gz1270。"
        )
    return normalized
