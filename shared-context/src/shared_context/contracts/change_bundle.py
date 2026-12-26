from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from typing import Any, Mapping
import xml.etree.ElementTree as ET

from .text_quality import require_clean_canonical_text
from .work_media import validate_media_id


CHANGE_BUNDLE_SCHEMA = "work_intent_change_bundle.v1"
CHANGE_BUNDLE_FILENAME = "change-bundle.zip"
CHANGE_BUNDLE_MODES = ("none", "auto", "paths")

CHANGE_BUNDLE_MAX_PATCH_FILE_BYTES = 1 * 1024 * 1024
CHANGE_BUNDLE_MAX_PATCH_TOTAL_BYTES = 16 * 1024 * 1024
CHANGE_BUNDLE_MAX_BLOB_FILE_BYTES = 12 * 1024 * 1024
CHANGE_BUNDLE_MAX_BLOB_TOTAL_BYTES = 32 * 1024 * 1024
CHANGE_BUNDLE_MAX_ZIP_BYTES = 48 * 1024 * 1024
CHANGE_BUNDLE_MAX_EXTRACT_BYTES = 128 * 1024 * 1024
CHANGE_BUNDLE_MAX_FILES_PER_REPO = 200
CHANGE_BUNDLE_MAX_EXCEL_DIFF_ROWS = 400
CHANGE_BUNDLE_TTL_DAYS = 14

EXCEL_CONFIG_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xls", ".xlsb"})
XLSX_DIFFABLE_SUFFIXES = frozenset({".xlsx", ".xlsm"})
SHADER_SUFFIXES = frozenset(
    {".shader", ".hlsl", ".cginc", ".glsl", ".compute", ".shadergraph", ".shadersubgraph"}
)
UNITY_ASSET_SUFFIXES = frozenset(
    {
        ".prefab",
        ".mat",
        ".unity",
        ".anim",
        ".controller",
        ".overridecontroller",
        ".asset",
        ".meta",
        ".lighting",
        ".rendertexture",
        ".physicmaterial",
        ".guiskin",
        ".fontsettings",
        ".playable",
        ".mask",
        ".mixer",
    }
)
CODE_SUFFIXES = frozenset(
    {
        ".lua",
        ".cs",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".c",
        ".cpp",
        ".cc",
        ".h",
        ".hpp",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".proto",
        ".sql",
        ".sh",
        ".ps1",
        ".bat",
        ".cmake",
    }
)
CONFIG_TEXT_SUFFIXES = frozenset(
    {
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".xml",
        ".ini",
        ".cfg",
        ".csv",
        ".tsv",
        ".txt",
        ".md",
        ".uxml",
        ".uss",
    }
)
BINARY_ASSET_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".tga",
        ".psd",
        ".exr",
        ".hdr",
        ".tif",
        ".tiff",
        ".webp",
        ".gif",
        ".bmp",
        ".fbx",
        ".obj",
        ".blend",
        ".max",
        ".mb",
        ".ma",
        ".wav",
        ".mp3",
        ".ogg",
        ".bank",
        ".ttf",
        ".otf",
        ".dll",
        ".so",
        ".dylib",
        ".a",
        ".bundle",
        ".ab",
        ".unitypackage",
        ".bytes",
        ".zip",
        ".7z",
        ".rar",
        ".pdf",
        ".mp4",
        ".mov",
        ".webm",
    }
)

_CELL_REF_RE = re.compile(r"^([A-Za-z]+)(\d+)$")
_FIELD_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def normalize_change_bundle_mode(value: Any, *, default: str = "none") -> str:
    raw = str(value or "").strip().casefold()
    if not raw:
        return default if default in CHANGE_BUNDLE_MODES else "none"
    if raw in {"none", "false", "off", "0", "no"}:
        return "none"
    if raw in {"auto", "true", "on", "1", "yes", "dirty", "git"}:
        return "auto"
    if raw in {"paths", "files", "explicit"}:
        return "paths"
    raise ValueError(f"change_bundle_mode_invalid:{raw}")


def classify_change_file(rel_path: str) -> str:
    suffix = Path(str(rel_path or "")).suffix.casefold()
    if suffix in EXCEL_CONFIG_SUFFIXES:
        return "excel_config"
    if suffix in SHADER_SUFFIXES:
        return "shader"
    if suffix in UNITY_ASSET_SUFFIXES:
        return "unity_asset"
    if suffix in CODE_SUFFIXES:
        return "code"
    if suffix in CONFIG_TEXT_SUFFIXES:
        return "config_text"
    if suffix in BINARY_ASSET_SUFFIXES:
        return "binary_asset"
    return "other"


def is_change_bundle_media(item: Mapping[str, Any]) -> bool:
    if not isinstance(item, Mapping):
        return False
    name = str(item.get("file_name") or "").strip().casefold()
    return name == CHANGE_BUNDLE_FILENAME or name.endswith("-" + CHANGE_BUNDLE_FILENAME)


def normalize_change_bundle_summary(value: Any) -> dict[str, Any]:
    """Validate compact change-bundle metadata stored inside a Work Intent payload."""

    if not value:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("work_intent_change_bundle_invalid")
    allowed = {
        "schema",
        "media_id",
        "file_name",
        "size_bytes",
        "repo_count",
        "total_files",
        "patch_files",
        "excel_diff_files",
        "blob_files",
        "skipped_files",
        "repos",
    }
    if set(value) - allowed:
        raise ValueError("work_intent_change_bundle_unknown_fields")
    schema = str(value.get("schema") or CHANGE_BUNDLE_SCHEMA).strip()
    if schema != CHANGE_BUNDLE_SCHEMA:
        raise ValueError("work_intent_change_bundle_schema_invalid")
    media_id = validate_media_id(value.get("media_id", ""))
    file_name = str(value.get("file_name") or CHANGE_BUNDLE_FILENAME).strip()
    if not file_name or len(file_name) > 240 or not file_name.casefold().endswith(".zip"):
        raise ValueError("work_intent_change_bundle_filename_invalid")
    require_clean_canonical_text(file_name, error_prefix="work_intent_change_bundle")

    def _nonneg_int(key: str) -> int:
        raw = value.get(key, 0)
        if type(raw) is not int or raw < 0:
            raise ValueError(f"work_intent_change_bundle_{key}_invalid")
        return raw

    raw_repos = value.get("repos") or []
    if not isinstance(raw_repos, list) or len(raw_repos) > 32:
        raise ValueError("work_intent_change_bundle_repos_invalid")
    repos: list[dict[str, Any]] = []
    for entry in raw_repos:
        if not isinstance(entry, Mapping):
            raise ValueError("work_intent_change_bundle_repo_invalid")
        repo_key = str(entry.get("repo_key") or "").strip()[:160]
        repo_name = str(entry.get("repo_name") or "").strip()[:120]
        branch = str(entry.get("branch") or "").strip()[:120]
        head_sha = str(entry.get("head_sha") or "").strip()[:64]
        file_count = entry.get("file_count", 0)
        if not repo_key or type(file_count) is not int or file_count < 0:
            raise ValueError("work_intent_change_bundle_repo_invalid")
        raw_samples = entry.get("sample_files") or []
        if not isinstance(raw_samples, list):
            raise ValueError("work_intent_change_bundle_repo_invalid")
        samples = [
            str(s).strip()[:240]
            for s in raw_samples[:12]
            if isinstance(s, str) and str(s).strip()
        ]
        repos.append(
            {
                "repo_key": repo_key,
                "repo_name": repo_name or repo_key,
                "branch": branch,
                "head_sha": head_sha,
                "file_count": file_count,
                "sample_files": samples,
            }
        )

    return {
        "schema": schema,
        "media_id": media_id,
        "file_name": file_name,
        "size_bytes": _nonneg_int("size_bytes"),
        "repo_count": _nonneg_int("repo_count"),
        "total_files": _nonneg_int("total_files"),
        "patch_files": _nonneg_int("patch_files"),
        "excel_diff_files": _nonneg_int("excel_diff_files"),
        "blob_files": _nonneg_int("blob_files"),
        "skipped_files": _nonneg_int("skipped_files"),
        "repos": repos,
    }


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _index_to_col_letters(idx: int) -> str:
    n = idx + 1
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars)) or "A"


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _clean_cell_text(value: str) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    if "\n" in text:
        text = text.replace("\n", "\\n")
    return text.strip()


def _trim_row(row: list[str]) -> list[str]:
    end = len(row)
    while end > 0 and not row[end - 1]:
        end -= 1
    return row[:end]


def _parse_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except (KeyError, ET.ParseError, zipfile.BadZipFile):
        return []
    strings: list[str] = []
    for elem in root:
        if _local_tag(elem.tag) != "si":
            continue
        parts: list[str] = []
        for sub in elem.iter():
            if _local_tag(sub.tag) == "t" and sub.text:
                parts.append(sub.text)
        strings.append("".join(parts))
    return strings


def _workbook_sheets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    names = set(zf.namelist())
    if "xl/workbook.xml" not in names:
        return []
    rels_map: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        try:
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rels_root:
                if _local_tag(rel.tag) != "Relationship":
                    continue
                rid = str(rel.attrib.get("Id") or "")
                target = str(rel.attrib.get("Target") or "").lstrip("/")
                if rid and target:
                    if not target.startswith("xl/"):
                        target = "xl/" + target
                    rels_map[rid] = target
        except (KeyError, ET.ParseError, zipfile.BadZipFile):
            pass

    sheets: list[tuple[str, str]] = []
    try:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
    except (KeyError, ET.ParseError, zipfile.BadZipFile):
        return []
    for elem in wb_root.iter():
        if _local_tag(elem.tag) != "sheet":
            continue
        title = str(elem.attrib.get("name") or "").strip()
        rid = ""
        for k, v in elem.attrib.items():
            if _local_tag(k) == "id":
                rid = str(v)
                break
        target = rels_map.get(rid, "")
        if title and target and target in names:
            sheets.append((title, target))
    return sheets


def parse_xlsx_bytes(data: bytes, *, max_rows_per_sheet: int = 20000) -> dict[str, list[list[str]]]:
    """Parse an .xlsx/.xlsm workbook into {sheet_name: rows} using only the Python stdlib."""

    result: dict[str, list[list[str]]] = {}
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        shared_strings = _parse_shared_strings(zf)
        for sheet_name, xml_path in _workbook_sheets(zf):
            try:
                ws_root = ET.fromstring(zf.read(xml_path))
            except (KeyError, ET.ParseError, zipfile.BadZipFile):
                continue
            rows_by_idx: dict[int, list[str]] = {}
            max_row_seen = 0
            for elem in ws_root.iter():
                if _local_tag(elem.tag) != "row":
                    continue
                raw_r = elem.attrib.get("r")
                row_idx = int(raw_r) - 1 if (raw_r and raw_r.isdigit()) else max_row_seen
                if row_idx >= max_rows_per_sheet:
                    continue
                max_row_seen = max(max_row_seen, row_idx + 1)
                row_cells: dict[int, str] = {}
                next_col = 0
                for cell in elem:
                    if _local_tag(cell.tag) != "c":
                        continue
                    ref = str(cell.attrib.get("r") or "")
                    m = _CELL_REF_RE.match(ref)
                    col_idx = _col_letters_to_index(m.group(1)) if m else next_col
                    next_col = col_idx + 1
                    cell_type = str(cell.attrib.get("t") or "")
                    val = ""
                    if cell_type == "inlineStr":
                        parts = [
                            sub.text
                            for sub in cell.iter()
                            if _local_tag(sub.tag) == "t" and sub.text
                        ]
                        val = "".join(parts)
                    else:
                        v_elem = None
                        for child in cell:
                            if _local_tag(child.tag) == "v":
                                v_elem = child
                                break
                        raw_v = v_elem.text if (v_elem is not None and v_elem.text is not None) else ""
                        if cell_type == "s":
                            try:
                                idx = int(raw_v)
                                val = shared_strings[idx] if 0 <= idx < len(shared_strings) else raw_v
                            except ValueError:
                                val = raw_v
                        elif cell_type == "b":
                            val = "TRUE" if raw_v == "1" else "FALSE"
                        else:
                            val = raw_v
                    cleaned = _clean_cell_text(val)
                    if cleaned:
                        row_cells[col_idx] = cleaned
                if row_cells:
                    width = max(row_cells) + 1
                    row_list = [row_cells.get(c, "") for c in range(width)]
                    rows_by_idx[row_idx] = _trim_row(row_list)
            if not rows_by_idx:
                result[sheet_name] = []
                continue
            final_len = max(rows_by_idx) + 1
            rows = [rows_by_idx.get(i, []) for i in range(final_len)]
            while rows and not rows[-1]:
                rows.pop()
            result[sheet_name] = rows
    return result


def _detect_sheet_headers_and_data_start(rows: list[list[str]]) -> tuple[list[str], int]:
    """Detect column headers (handling single-row and game multi-row comment+field headers)."""

    if not rows:
        return [], 0
    non_empty_top = [(idx, row) for idx, row in enumerate(rows[:4]) if any(cell for cell in row)]
    if not non_empty_top:
        return [], 0

    # Check if row 1..2 looks like English field identifiers (e.g. Row0=中文说明, Row1=field_name).
    ident_row_idx = -1
    for idx, row in non_empty_top:
        filled = [c for c in row if c]
        if len(filled) >= 2 and sum(1 for c in filled if _FIELD_IDENT_RE.fullmatch(c)) >= max(2, int(len(filled) * 0.6)):
            ident_row_idx = idx
            break

    if ident_row_idx > 0:
        title_row = rows[ident_row_idx - 1]
        ident_row = rows[ident_row_idx]
        width = max(len(title_row), len(ident_row))
        headers = []
        for col in range(width):
            name = ident_row[col] if col < len(ident_row) else ""
            label = title_row[col] if col < len(title_row) else ""
            if name and label and label != name:
                headers.append(f"{name}({label[:16]})")
            elif name or label:
                headers.append(name or label)
            else:
                headers.append(_index_to_col_letters(col))
        return headers, ident_row_idx + 1

    first_idx, first_row = non_empty_top[0]
    headers = [cell if cell else _index_to_col_letters(i) for i, cell in enumerate(first_row)]
    return headers, first_idx + 1


def _col_name(headers: list[str], col: int) -> str:
    if col < len(headers) and headers[col]:
        return headers[col]
    return _index_to_col_letters(col)


def _format_row_preview(row: list[str], headers: list[str], *, max_cols: int = 12) -> str:
    pairs = []
    for idx, val in enumerate(row):
        if not val:
            continue
        shown = val if len(val) <= 80 else val[:77] + "..."
        pairs.append(f"{_col_name(headers, idx)}={shown}")
        if len(pairs) >= max_cols:
            remaining = sum(1 for v in row[idx + 1 :] if v)
            if remaining:
                pairs.append(f"...(+{remaining}列)")
            break
    return ", ".join(pairs) if pairs else "(空行)"


def _can_key_by_first_col(rows: list[list[str]], start: int) -> bool:
    keys: list[str] = []
    non_empty = 0
    for row in rows[start:]:
        if not any(row):
            continue
        non_empty += 1
        key = row[0] if row else ""
        if key:
            keys.append(key)
    if non_empty == 0 or len(keys) < max(1, int(non_empty * 0.8)):
        return False
    return len(set(keys)) == len(keys)


def diff_xlsx_bytes(
    old_bytes: bytes | None,
    new_bytes: bytes | None,
    *,
    rel_path: str,
    max_diff_rows: int = CHANGE_BUNDLE_MAX_EXCEL_DIFF_ROWS,
) -> dict[str, Any]:
    """Compute a compact, AI-readable Markdown diff between two .xlsx byte snapshots."""

    try:
        old_sheets = parse_xlsx_bytes(old_bytes) if old_bytes else {}
        new_sheets = parse_xlsx_bytes(new_bytes) if new_bytes else {}
    except (zipfile.BadZipFile, ET.ParseError, OSError, ValueError) as exc:
        return {
            "status": "parse_failed",
            "reason": str(exc)[:200],
            "markdown": (
                f"# Excel Diff: `{rel_path}`\n\n"
                f"无法解析 `.xlsx` 内部 XML（{str(exc)[:120]}），请直接查看 `blobs/` 附带原件。\n"
            ),
            "sheets_changed": 0,
            "rows_added": 0,
            "rows_modified": 0,
            "rows_deleted": 0,
            "truncated": False,
        }

    all_sheet_names: list[str] = []
    for name in [*old_sheets.keys(), *new_sheets.keys()]:
        if name not in all_sheet_names:
            all_sheet_names.append(name)

    lines = [f"# Excel Diff: `{rel_path}`", ""]
    sheets_changed = 0
    total_added = 0
    total_modified = 0
    total_deleted = 0
    emitted_rows = 0
    truncated = False

    for sheet_name in all_sheet_names:
        old_rows = old_sheets.get(sheet_name)
        new_rows = new_sheets.get(sheet_name)
        if old_rows == new_rows:
            continue
        sheets_changed += 1

        if old_rows is None and new_rows is not None:
            headers, start = _detect_sheet_headers_and_data_start(new_rows)
            data_rows = [r for r in new_rows[start:] if any(r)]
            total_added += len(data_rows)
            lines.append(f"## Sheet `{sheet_name}` (新增工作表，共 {len(data_rows)} 条数据行)")
            if headers:
                lines.append(f"- 表头：{', '.join(headers[:20])}" + (" ..." if len(headers) > 20 else ""))
            for r_idx, row in enumerate(new_rows[start:], start=start + 1):
                if not any(row):
                    continue
                if emitted_rows >= max_diff_rows:
                    truncated = True
                    lines.append(f"- ...（已达差异行上限 {max_diff_rows}，其余新增行已折叠）")
                    break
                lines.append(f"- `[+行{r_idx}]` {_format_row_preview(row, headers)}")
                emitted_rows += 1
            lines.append("")
            continue

        if new_rows is None and old_rows is not None:
            headers, start = _detect_sheet_headers_and_data_start(old_rows)
            data_rows = [r for r in old_rows[start:] if any(r)]
            total_deleted += len(data_rows)
            lines.append(f"## Sheet `{sheet_name}` (删除工作表，原 {len(data_rows)} 条数据行)")
            lines.append("")
            continue

        assert old_rows is not None and new_rows is not None
        old_headers, old_start = _detect_sheet_headers_and_data_start(old_rows)
        new_headers, new_start = _detect_sheet_headers_and_data_start(new_rows)
        headers = new_headers or old_headers
        start = max(old_start, new_start)

        sheet_lines: list[str] = []
        if old_headers != new_headers:
            added_cols = [c for c in new_headers if c and c not in old_headers]
            removed_cols = [c for c in old_headers if c and c not in new_headers]
            if added_cols or removed_cols:
                parts = []
                if added_cols:
                    parts.append(f"新增列: {', '.join(added_cols[:15])}")
                if removed_cols:
                    parts.append(f"删除列: {', '.join(removed_cols[:15])}")
                sheet_lines.append("- 表头变更：" + "；".join(parts))

        # Check top header/meta rows if any changed
        for h_idx in range(start):
            o_row = old_rows[h_idx] if h_idx < len(old_rows) else []
            n_row = new_rows[h_idx] if h_idx < len(new_rows) else []
            if o_row != n_row and emitted_rows < max_diff_rows:
                diffs = []
                for c in range(max(len(o_row), len(n_row))):
                    ov = o_row[c] if c < len(o_row) else ""
                    nv = n_row[c] if c < len(n_row) else ""
                    if ov != nv:
                        diffs.append(f"{_index_to_col_letters(c)}: `{ov}` → `{nv}`")
                if diffs:
                    sheet_lines.append(f"- `[~表头行{h_idx + 1}]` " + " | ".join(diffs[:10]))
                    emitted_rows += 1

        use_key = _can_key_by_first_col(old_rows, start) and _can_key_by_first_col(new_rows, start)
        sheet_added = 0
        sheet_modified = 0
        sheet_deleted = 0

        if use_key:
            old_map = {
                row[0]: (idx + 1, row)
                for idx, row in enumerate(old_rows[start:], start=start)
                if any(row) and row[0]
            }
            new_map = {
                row[0]: (idx + 1, row)
                for idx, row in enumerate(new_rows[start:], start=start)
                if any(row) and row[0]
            }
            ordered_keys = list(new_map.keys()) + [k for k in old_map if k not in new_map]
            for key in ordered_keys:
                o_entry = old_map.get(key)
                n_entry = new_map.get(key)
                if o_entry is None and n_entry is not None:
                    sheet_added += 1
                    total_added += 1
                    if emitted_rows < max_diff_rows:
                        sheet_lines.append(
                            f"- `[+ID={key} 行{n_entry[0]}]` {_format_row_preview(n_entry[1], headers)}"
                        )
                        emitted_rows += 1
                    else:
                        truncated = True
                elif n_entry is None and o_entry is not None:
                    sheet_deleted += 1
                    total_deleted += 1
                    if emitted_rows < max_diff_rows:
                        sheet_lines.append(
                            f"- `[-ID={key} 原行{o_entry[0]}]` {_format_row_preview(o_entry[1], old_headers)}"
                        )
                        emitted_rows += 1
                    else:
                        truncated = True
                elif o_entry is not None and n_entry is not None and o_entry[1] != n_entry[1]:
                    sheet_modified += 1
                    total_modified += 1
                    if emitted_rows < max_diff_rows:
                        o_r, n_r = o_entry[1], n_entry[1]
                        col_diffs = []
                        for c in range(max(len(o_r), len(n_r))):
                            ov = o_r[c] if c < len(o_r) else ""
                            nv = n_r[c] if c < len(n_r) else ""
                            if ov != nv:
                                col_diffs.append(f"{_col_name(headers, c)}: `{ov}` → `{nv}`")
                        sheet_lines.append(
                            f"- `[~ID={key} 行{n_entry[0]}]` " + " | ".join(col_diffs[:12])
                            + (f" ...(+{len(col_diffs) - 12}列)" if len(col_diffs) > 12 else "")
                        )
                        emitted_rows += 1
                    else:
                        truncated = True
        else:
            max_len = max(len(old_rows), len(new_rows))
            for idx in range(start, max_len):
                o_r = old_rows[idx] if idx < len(old_rows) else []
                n_r = new_rows[idx] if idx < len(new_rows) else []
                if o_r == n_r:
                    continue
                if not any(o_r) and any(n_r):
                    sheet_added += 1
                    total_added += 1
                    if emitted_rows < max_diff_rows:
                        sheet_lines.append(f"- `[+行{idx + 1}]` {_format_row_preview(n_r, headers)}")
                        emitted_rows += 1
                    else:
                        truncated = True
                elif any(o_r) and not any(n_r):
                    sheet_deleted += 1
                    total_deleted += 1
                    if emitted_rows < max_diff_rows:
                        sheet_lines.append(f"- `[-行{idx + 1}]` {_format_row_preview(o_r, old_headers)}")
                        emitted_rows += 1
                    else:
                        truncated = True
                else:
                    sheet_modified += 1
                    total_modified += 1
                    if emitted_rows < max_diff_rows:
                        col_diffs = []
                        for c in range(max(len(o_r), len(n_r))):
                            ov = o_r[c] if c < len(o_r) else ""
                            nv = n_r[c] if c < len(n_r) else ""
                            if ov != nv:
                                col_diffs.append(f"{_col_name(headers, c)}: `{ov}` → `{nv}`")
                        sheet_lines.append(
                            f"- `[~行{idx + 1}]` " + " | ".join(col_diffs[:12])
                            + (f" ...(+{len(col_diffs) - 12}列)" if len(col_diffs) > 12 else "")
                        )
                        emitted_rows += 1
                    else:
                        truncated = True

        key_note = "按首列主键对齐" if use_key else "按行号对齐"
        lines.append(
            f"## Sheet `{sheet_name}` (+{sheet_added} / ~{sheet_modified} / -{sheet_deleted}，{key_note})"
        )
        lines.extend(sheet_lines)
        if truncated:
            lines.append(f"- ...（已达差异行上限 {max_diff_rows}，其余变更行已折叠）")
        lines.append("")

    if sheets_changed == 0:
        lines.append("工作表单元格内容无实质差异（可能仅格式/样式/元数据变化）。")

    return {
        "status": "ok",
        "markdown": "\n".join(lines).rstrip() + "\n",
        "sheets_changed": sheets_changed,
        "rows_added": total_added,
        "rows_modified": total_modified,
        "rows_deleted": total_deleted,
        "truncated": truncated,
    }
