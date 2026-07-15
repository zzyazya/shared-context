from __future__ import annotations


def is_quoted_or_forwarded_text(text: str) -> bool:
    """Conservatively flag text that is presented as somebody else's words."""

    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if any(line.startswith((">", "|", "转发：", "转发:", "引用：", "引用:")) for line in lines):
        return True
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in ("forwarded message", "begin quote", "他说：", "她说："))
