from __future__ import annotations

import re

from .text_quality import require_clean_canonical_text

USER_ID_MIN_LENGTH = 4
USER_ID_MAX_LENGTH = 32
USER_ID_BODY = r"[a-z0-9]{4,32}"
USER_ID_PATTERN = re.compile(rf"^{USER_ID_BODY}$")
USER_ID_FORMAT = "至少 4 位字母或数字（最长 32 位），例如 gz0001、alice、dev1024"
RESERVED_USER_IDS = frozenset(
    {
        "all",
        "everyone",
        "team",
        "public",
        "private",
        "admin",
        "system",
        "root",
        "guest",
        "null",
        "none",
        "anonymous",
        "default",
        "broadcast",
        "unknown",
        "user",
        "member",
        "owner",
        "self",
        "local",
    }
)
DISPLAY_NAME_MAX_LENGTH = 160
JOB_TITLE_MAX_LENGTH = 40


class IdentityError(ValueError):
    pass


def normalize_user_id(user_id: str) -> str:
    return user_id.strip().lower()


def validate_user_id(user_id: str) -> str:
    normalized = normalize_user_id(user_id)
    if not normalized:
        raise IdentityError("user_id_required")
    if not USER_ID_PATTERN.fullmatch(normalized):
        raise IdentityError(f"user_id 必须为 {USER_ID_FORMAT}。")
    if normalized in RESERVED_USER_IDS:
        raise IdentityError(f"user_id 不能使用系统保留词：{normalized}。")
    return normalized


def normalize_identity_profile(display_name: str, job_title: str) -> tuple[str, str]:
    fields = (
        ("display_name", display_name, DISPLAY_NAME_MAX_LENGTH),
        ("job_title", job_title, JOB_TITLE_MAX_LENGTH),
    )
    normalized = []
    for field, value, limit in fields:
        if not isinstance(value, str) or len(value) > limit:
            raise IdentityError(f"identity_profile_{field}_invalid")
        require_clean_canonical_text(value, error_prefix=f"identity_profile_{field}_invalid")
        normalized.append(" ".join(value.split()))
    return normalized[0], normalized[1]
