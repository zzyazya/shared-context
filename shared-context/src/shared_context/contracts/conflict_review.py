from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from .utils import sha256_text, stable_id

# Soft-state lifecycle & anti-bloat defaults
CONFLICT_HOT_HOURS = 2.0
CONFLICT_WARM_HOURS = 24.0
CONFLICT_STALE_HOURS = 72.0
CONFLICT_STALE_DROP_HOURS = 168.0  # 7 days: drop untouched local dirty files
CONFLICT_OFFLINE_RETAIN_HOURS = 24.0
CONFLICT_HARD_PURGE_HOURS = 72.0  # 3 days without heartbeat -> physical DELETE
CONFLICT_REVIEW_TTL_DAYS = 7
CONFLICT_PAYLOAD_TTL_SECONDS = 900  # 15 minutes burn-after-read relay TTL
CONFLICT_GRANT_TTL_SECONDS = 7200  # 2 hours short-lived peer grant
CONFLICT_MAX_FILES_PER_REPO = 200
CONFLICT_MAX_AUTO_PEERS = 3
CONFLICT_CROWD_MIN_PEERS = 3
CONFLICT_CROWD_RATIO = 0.40
CONFLICT_MAX_PATCH_BYTES = 512 * 1024
CONFLICT_MAX_BUNDLE_BYTES = 2 * 1024 * 1024
CONFLICT_MAX_SUMMARY_CHARS = 12_000
CONFLICT_EXCEL_DIFF_MAX_BYTES = 2 * 1024 * 1024
CONFLICT_EXCEL_DIFF_MAX_FILES = 5
CONFLICT_EXCEL_DIFF_TIMEOUT_SECONDS = 4.0

CONFLICT_REVIEW_TRIGGER_MODES = ("auto", "high_risk_only", "ask_sender")
CONFLICT_EXCHANGE_MODES = ("auto", "patch", "excel_diff", "ask_ai")
CONFLICT_RESPONSE_MODES = ("patch", "excel_diff", "ai_summary", "declined")
CONFLICT_PROVENANCES = ("agent_touched", "substantive_local", "manual_web", "engine_noise")

INTERNAL_CONFLICT_REVIEW_ENV = "SHARED_CONTEXT_INTERNAL_CONFLICT_REVIEW"
INTERNAL_CONFLICT_REVIEW_MARKER = "[shared-context-internal-conflict-review]"
CONFLICT_REVIEW_NOTIFICATION_EVENT = "conflict_review_request"
CONFLICT_REVIEW_RESULT_EVENT = "conflict_review_result"

# Central Broker HTTP endpoints
CONFLICT_PRESENCE_SYNC_PATH = "/conflicts/presence/sync"
CONFLICT_PRESENCE_HEARTBEAT_PATH = "/conflicts/presence/heartbeat"
CONFLICT_PRESENCE_CLEAR_PATH = "/conflicts/presence/clear"
CONFLICT_CHECK_PATH = "/conflicts/check"
CONFLICT_REVIEWS_CREATE_PATH = "/conflicts/reviews/create"
CONFLICT_REVIEWS_PENDING_PATH = "/conflicts/reviews/pending"
CONFLICT_REVIEWS_RESPOND_PATH = "/conflicts/reviews/respond"
CONFLICT_REVIEWS_STATUS_PATH = "/conflicts/reviews/status"
WEB_CONFLICT_FILES_PATH = "/web/conflicts/files"
WEB_CONFLICT_FILES_MUTATE_PATH = "/web/conflicts/files/mutate"

EXCEL_CONFIG_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xlsb", ".xls"})
XLSX_FAST_DIFF_SUFFIXES = frozenset({".xlsx", ".xlsm"})
BINARY_NON_PATCH_SUFFIXES = frozenset(
    {
        ".xlsx",
        ".xlsm",
        ".xlsb",
        ".xls",
        ".png",
        ".jpg",
        ".jpeg",
        ".tga",
        ".psd",
        ".fbx",
        ".wav",
        ".mp3",
        ".ogg",
        ".mp4",
        ".webm",
        ".dll",
        ".so",
        ".dylib",
        ".exe",
        ".zip",
        ".7z",
        ".rar",
        ".pdf",
    }
)
ALWAYS_IGNORE_DIRS = frozenset(
    {
        ".git",
        ".svn",
        ".vs",
        ".idea",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        "library",
        "temp",
        "obj",
        "logs",
        "usersettings",
    }
)
ALWAYS_IGNORE_SUFFIXES = frozenset(
    {".csproj", ".sln", ".suo", ".user", ".pidb", ".tmp", ".log"}
)

# Unity .meta YAML diff filtering: separate engine auto-churn from real edits.
UNITY_META_NOISE_KEYS = frozenset(
    {
        "timecreated",
        "licensetype",
        "fileformatversion",
        "serializedversion",
    }
)
UNITY_META_AB_KEYS = frozenset({"assetbundlename", "assetbundlevariant"})
UNITY_META_GUID_KEYS = frozenset({"guid"})
UNITY_META_IMPORTER_KEYS = frozenset(
    {
        "userdata",
        "externalobjects",
        "maxtexturesize",
        "texturecompression",
        "spriteborder",
        "spritepivot",
        "spritemode",
        "spritepixelstounits",
        "isreadable",
        "mipmapenabled",
        "enablemipmap",
        "clipanimations",
        "globalscale",
        "executionorder",
        "platformdata",
        "labels",
        "packingtag",
        "alphaistransparency",
        "srgbtexture",
        "compressionquality",
        "crunchedcompression",
        "meshcompression",
        "importanimation",
        "importmaterials",
        "filtermode",
        "wrapmode",
        "aniso",
        "texturetype",
        "textureshape",
    }
)

_SCP_GIT_URL_RE = re.compile(r"^(?:[^@\s/]+@)?([^:/\s]+):(.+)$")
_YAML_KEY_RE = re.compile(r"^\s*-?\s*([A-Za-z0-9_.-]+)\s*:(.*)$")
_CONFLICT_REVIEW_ID_RE = re.compile(r"^crev_[a-f0-9]{10,32}$")


def validate_conflict_review_id(review_id: str) -> str:
    cleaned = str(review_id or "").strip()
    if not _CONFLICT_REVIEW_ID_RE.fullmatch(cleaned):
        raise ValueError("conflict_review_id_invalid")
    return cleaned


def normalize_git_origin_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").casefold()
        port = f":{parsed.port}" if parsed.port else ""
        path = parsed.path.strip("/")
        normalized = f"{host}{port}/{path}" if host else path
    else:
        scp = _SCP_GIT_URL_RE.match(raw)
        if scp and not re.match(r"^[A-Za-z]:[\\/]", raw):
            host = scp.group(1).casefold()
            path = scp.group(2).replace("\\", "/").strip("/")
            normalized = f"{host}/{path}"
        else:
            normalized = raw.replace("\\", "/").strip("/")
    normalized = normalized.casefold().rstrip("/")
    if normalized.endswith(".git"):
        normalized = normalized[:-4]
    return normalized


def repo_key_from_git_origin(origin_url: str, *, fallback_name: str = "") -> str:
    normalized = normalize_git_origin_url(origin_url)
    if normalized:
        return stable_id("gitrepo", normalized)
    fallback = str(fallback_name or "").strip().casefold()
    if fallback:
        return stable_id("gitlocal", fallback)
    return ""


def normalize_rel_path(path: str) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.lstrip("/")
    if not raw:
        return ""
    parts: list[str] = []
    for segment in raw.split("/"):
        if not segment or segment == ".":
            continue
        if segment == "..":
            return ""
        parts.append(segment)
    return "/".join(parts)


def canonical_path_key(rel_path: str) -> str:
    return normalize_rel_path(rel_path).casefold()


def is_excel_config_path(rel_path: str) -> bool:
    return Path(rel_path).suffix.casefold() in EXCEL_CONFIG_SUFFIXES


def is_fast_excel_diff_path(rel_path: str) -> bool:
    return Path(rel_path).suffix.casefold() in XLSX_FAST_DIFF_SUFFIXES


def is_binary_non_patch_path(rel_path: str) -> bool:
    return Path(rel_path).suffix.casefold() in BINARY_NON_PATCH_SUFFIXES


def is_always_ignored_path(rel_path: str) -> bool:
    norm = normalize_rel_path(rel_path)
    if not norm:
        return True
    parts = [part.casefold() for part in norm.split("/")]
    if any(part in ALWAYS_IGNORE_DIRS for part in parts[:-1]):
        return True
    filename = parts[-1]
    if filename.startswith("~$"):
        # Office temporary lock files are ignored in Phase 1 WIP presence.
        return True
    if Path(filename).suffix.casefold() in ALWAYS_IGNORE_SUFFIXES:
        return True
    return False


def classify_hotness(
    age_seconds: float,
    *,
    hot_hours: float = CONFLICT_HOT_HOURS,
    warm_hours: float = CONFLICT_WARM_HOURS,
    stale_hours: float = CONFLICT_STALE_HOURS,
    stale_drop_hours: float = CONFLICT_STALE_DROP_HOURS,
) -> str:
    hours = max(0.0, float(age_seconds)) / 3600.0
    if hours <= hot_hours:
        return "hot"
    if hours <= warm_hours:
        return "warm"
    if hours <= stale_hours:
        return "stale"
    if hours <= stale_drop_hours:
        return "stale"
    return "drop"


def classify_unity_meta_diff(
    diff_text: str,
    *,
    companion_asset_changed: bool = False,
) -> tuple[bool, str]:
    """Classify a Unity .meta git diff into (is_substantive, reason_tag).

    Filters pure whitespace/EOL churn, known Unity reimport noise fields, and
    orphan guid-only rewrites (Unity auto-regenerating duplicate GUIDs on editor
    load when the companion asset itself was not touched) while preserving real
    edits like assetBundleName, importer params, and paired guid changes.
    """
    changed_lines: list[str] = []
    for raw_line in str(diff_text or "").splitlines():
        if raw_line.startswith(("+++ ", "--- ", "@@ ", "diff ", "index ", "\\ ")):
            continue
        if not raw_line.startswith(("+", "-")):
            continue
        body = raw_line[1:].strip()
        if not body or body.startswith("#"):
            continue
        changed_lines.append(body)

    if not changed_lines:
        return False, "meta_whitespace_only"

    substantive_tags: set[str] = set()
    non_noise_unknown = False

    for line in changed_lines:
        if line in {"{}", "[]", "- {}", "- []"}:
            continue
        match = _YAML_KEY_RE.match(line)
        if match:
            key = match.group(1).casefold()
            value = match.group(2).strip()
            if key in UNITY_META_AB_KEYS:
                substantive_tags.add("meta:ab_name")
                continue
            if key in UNITY_META_GUID_KEYS:
                substantive_tags.add("meta:guid")
                continue
            if key in UNITY_META_IMPORTER_KEYS:
                substantive_tags.add("meta:importer")
                continue
            if key in UNITY_META_NOISE_KEYS:
                continue
            if value in {"{}", "[]"}:
                continue
            non_noise_unknown = True
        else:
            non_noise_unknown = True

    if "meta:ab_name" in substantive_tags:
        return True, "meta:ab_name"
    if "meta:importer" in substantive_tags:
        return True, "meta:importer"
    if non_noise_unknown:
        return True, "meta:other"
    if "meta:guid" in substantive_tags:
        if companion_asset_changed:
            return True, "meta:guid"
        return False, "meta_guid_only_noise"
    return False, "meta_engine_noise"


def is_empty_folder_unity_meta(meta_text: str) -> bool:
    """Return True when an untracked Unity .meta is a default empty-folder auto-generated stub."""
    has_folder_flag = False
    default_folder_keys = {
        "fileformatversion",
        "guid",
        "folderasset",
        "timecreated",
        "licensetype",
        "defaultimporter",
        "serializedversion",
    }
    blank_allowed_keys = {
        "externalobjects",
        "userdata",
        "assetbundlename",
        "assetbundlevariant",
    }
    for raw_line in str(meta_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _YAML_KEY_RE.match(line)
        if not match:
            return False
        key = match.group(1).casefold()
        value = match.group(2).strip()
        if key == "folderasset":
            if value.casefold() in {"yes", "true", "1"}:
                has_folder_flag = True
                continue
            return False
        if key in default_folder_keys:
            continue
        if key in blank_allowed_keys:
            if value not in {"", "{}", "[]", '""', "''"}:
                return False
            continue
        return False
    return has_folder_flag


def recommended_exchange_mode(
    rel_paths: Sequence[str],
    requested: str = "auto",
) -> str:
    mode = str(requested or "auto").strip().casefold()
    if mode == "ask_ai":
        return "ask_ai"
    if mode == "patch":
        return "patch"
    if mode == "excel_diff":
        return "excel_diff"
    has_fast_excel = False
    for p in rel_paths:
        if is_fast_excel_diff_path(p):
            has_fast_excel = True
            continue
        if is_excel_config_path(p) or is_binary_non_patch_path(p):
            return "ask_ai"
    if has_fast_excel:
        return "excel_diff"
    return "patch"


def conflict_diff_hash(text: str) -> str:
    cleaned = "\n".join(
        line.rstrip()
        for line in str(text or "").splitlines()
        if not line.startswith(("index ", "@@ "))
    ).strip()
    return sha256_text(cleaned)[:24] if cleaned else ""


def build_conflict_ai_review_prompt(
    *,
    review_id: str,
    requester_user_id: str,
    requester_display_name: str,
    repo_label: str,
    files: Sequence[str],
    goal: str,
    has_excel: bool,
    peer_count: int = 1,
) -> str:
    """Build a strictly read-only, anti-loop prompt for peer local AI conflict inspection."""
    requester = (
        f"{requester_display_name} ({requester_user_id})"
        if requester_display_name
        else requester_user_id or "同事"
    )
    file_bullets = "\n".join(f"- {path}" for path in files[:50])
    excel_hint = (
        "\n- 涉及 Excel 配置表时，请直接使用当前环境已挂载的 `qz_gateway` Excel MCP 服务读取并比对改动（不要尝试二进制 cat/diff），重点说明改了哪个 Sheet、哪些字段/表头以及大致主键 ID 范围。"
        if has_excel
        else ""
    )
    multi_hint = (
        f"\n- 注意：当前共有 {peer_count} 位成员涉及本次重叠文件，请尽量简明精准。"
        if peer_count > 1
        else ""
    )
    return (
        f"{INTERNAL_CONFLICT_REVIEW_MARKER}\n"
        f"你正在响应同事 {requester} 发起的一次【只读冲突预审请求】（review_id={review_id}）。\n"
        f"仓库：{repo_label}\n"
        f"对方当前目标：{goal or '提前核对重叠文件的改动，避免提交冲突'}\n"
        f"双方重合文件列表：\n{file_bullets}\n\n"
        "严格约束：\n"
        "- 只读查验！严禁修改、保存、提交或回退任何本地文件。\n"
        "- 严禁反向调用 `review_conflicts` 或再次向对方发起预审请求（防止循环）。"
        f"{excel_hint}"
        f"{multi_hint}\n\n"
        "请用简洁中文按以下结构回复（总长度控制在 600 字以内）：\n"
        "1. 每个重合文件具体改了什么（函数/模块/Sheet/表头/ID 范围）\n"
        "2. 改动意图（为什么改）\n"
        "3. 风险与合并建议（是否涉及表结构/公共接口变更、预计何时提交、建议谁先合并）\n"
    )


def validate_presence_files(files: Any) -> list[dict[str, Any]]:
    if not isinstance(files, list):
        raise ValueError("conflict_presence_files_must_be_list")
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in files[:CONFLICT_MAX_FILES_PER_REPO]:
        if not isinstance(raw, Mapping):
            continue
        rel_path = normalize_rel_path(str(raw.get("rel_path") or ""))
        if not rel_path or is_always_ignored_path(rel_path):
            continue
        key = canonical_path_key(rel_path)
        if key in seen:
            continue
        seen.add(key)
        provenance = str(raw.get("provenance") or "substantive_local").strip().casefold()
        if provenance not in CONFLICT_PROVENANCES:
            provenance = "substantive_local"
        if provenance == "engine_noise":
            continue
        hotness = str(raw.get("hotness") or "hot").strip().casefold()
        if hotness not in {"hot", "warm", "stale"}:
            hotness = "warm"
        cleaned.append(
            {
                "rel_path": rel_path,
                "path_key": key,
                "change_kind": str(raw.get("change_kind") or "M").strip()[:8] or "M",
                "hotness": hotness,
                "provenance": provenance,
                "mtime_epoch": float(raw.get("mtime_epoch") or 0.0),
                "size_bytes": max(0, int(raw.get("size_bytes") or 0)),
                "diff_hash": str(raw.get("diff_hash") or "").strip()[:32],
                "meta_tag": str(raw.get("meta_tag") or "").strip()[:32],
                "is_excel": bool(raw.get("is_excel", is_excel_config_path(rel_path))),
            }
        )
    return cleaned
