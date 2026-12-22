"""Build a reading view only after the caller has read the exact Design Note."""

import hashlib
from pathlib import Path
import re


GUIDES = Path(__file__).parent / ".local" / "design-guides"


def design_outline(content):
    parts = re.split(r"(?m)^##\s+演进过程[ \t]*\r?$", content, maxsplit=1)
    if len(parts) != 2:
        return []
    history = parts[1].strip()
    paragraphs = re.split(r"\n\s*\n", history)
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    try:
        guide = (GUIDES / f"{digest}.md").read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        guide = ""
    groups = {}
    topic = ""
    for raw in (guide or history).splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("### "):
            topic = line[4:].strip()
            continue
        if not topic or not line.startswith("- "):
            return []
        fields = [field.strip() for field in re.split(r"[|｜]", line[2:])]
        if len(fields) != (4 if guide else 3) or not all(fields):
            return []
        title, change, reason = fields[:3]
        refs = []
        if guide:
            for number in fields[3].split(","):
                if not re.fullmatch(r"[1-9][0-9]{0,3}", number) or int(number) > len(paragraphs):
                    return []
                refs.append(int(number))
        entry = {"title": title, "change": change, "reason": reason, "paragraphs": refs}
        rows = groups.setdefault(topic, [])
        if entry not in rows:
            rows.append(entry)
    return [{"title": name, "changes": changes} for name, changes in groups.items()]
