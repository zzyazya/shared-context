from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any


SEARCH_QUERY_MAX_CHARS = 2_000
SEARCH_QUERY_MAX_TERMS = 24
SEARCH_DOCUMENT_MAX_TERMS = 64
SEARCH_DOCUMENT_MAX_TERMS_PER_FIELD = 16

_QUERY_BASE_TERM = re.compile(r"[a-z0-9_.+#-]+|[\u4e00-\u9fff]+")
_CJK_TERM = re.compile(r"[\u4e00-\u9fff]+")
_DOCUMENT_STOP_TERMS = frozenset(
    {
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "also",
        "an",
        "and",
        "any",
        "are",
        "around",
        "as",
        "at",
        "before",
        "between",
        "bind",
        "both",
        "but",
        "by",
        "can",
        "cannot",
        "could",
        "did",
        "does",
        "doing",
        "done",
        "each",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "may",
        "might",
        "more",
        "most",
        "need",
        "not",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "out",
        "over",
        "same",
        "should",
        "something",
        "than",
        "the",
        "thing",
        "things",
        "think",
        "thinking",
        "this",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "those",
        "through",
        "to",
        "under",
        "until",
        "use",
        "used",
        "user",
        "using",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "with",
        "within",
        "without",
        "would",
        "want",
        "wants",
        "we",
        "will",
        "you",
        "your",
        "什么",
        "为什么",
        "如何",
        "怎么",
        "这个",
        "那个",
        "其中",
        "里面",
        "相关",
        "需要",
        "以及",
        "并且",
        "或者",
        "如果",
        "因为",
        "所以",
        "已经",
        "当前",
        "开始",
        "作为",
        "用于",
        "提供",
        "用户",
        "工作",
        "任务",
        "内容",
        "文件",
        "目录",
        "项目",
        "系统",
    }
)


@dataclass(frozen=True)
class SearchQueryContract:
    """One bounded query representation shared by every search/read plane."""

    value: str
    normalized: str
    terms: tuple[str, ...]

    @property
    def query_hash(self) -> str:
        digest = hashlib.sha256(self.value.encode("utf-8")).hexdigest()
        return f"sha256:{digest}"

    def audit_fields(self) -> dict[str, Any]:
        return {
            "query_hash": self.query_hash,
            "query_length": len(self.value),
            "term_count": len(self.terms),
        }


def validate_search_query(
    value: Any,
    *,
    allow_empty: bool = True,
    reason_prefix: str = "search_query",
) -> SearchQueryContract:
    """Validate the public query envelope before any local or central work.

    A Chinese clause is treated as one base term and expanded into a sampled,
    deterministic set of 2/3/4-character lexical windows.  Both the input base
    terms and the resulting work set are therefore bounded by the same budget.
    """

    if not isinstance(value, str):
        raise ValueError(f"{reason_prefix}_string_required")
    if len(value) > SEARCH_QUERY_MAX_CHARS:
        raise ValueError(f"{reason_prefix}_character_limit_exceeded")
    normalized = value.strip()
    if not normalized and not allow_empty:
        raise ValueError(f"{reason_prefix}_required")
    raw_terms = list(
        dict.fromkeys(
            match.casefold()
            for match in _QUERY_BASE_TERM.findall(normalized.casefold())
            if match.strip()
        )
    )
    if normalized and not raw_terms:
        raise ValueError(f"{reason_prefix}_term_required")
    if len(raw_terms) > SEARCH_QUERY_MAX_TERMS:
        raise ValueError(f"{reason_prefix}_term_limit_exceeded")
    return SearchQueryContract(
        value=value,
        normalized=normalized,
        terms=tuple(_bounded_terms(raw_terms)),
    )


def compose_bounded_search_query(
    values: Iterable[str],
    *,
    separator: str = "；",
    reason_prefix: str = "search_query",
) -> SearchQueryContract:
    """Compose prioritized fragments into one query that is valid by construction.

    Fragments are considered in caller order and deduplicated before joining.
    When the next fragment would cross the public character or base-term limit,
    the longest valid prefix is retained.  Lower-priority fragments are still
    considered because they may add only punctuation or terms already present.
    """

    if not isinstance(separator, str):
        raise ValueError(f"{reason_prefix}_separator_string_required")
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise ValueError(f"{reason_prefix}_fragments_array_required")
    fragments: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ValueError(f"{reason_prefix}_fragment_string_required")
        fragment = value.strip()
        key = fragment.casefold()
        if not fragment or key in seen:
            continue
        seen.add(key)
        fragments.append(fragment)

    selected = ""
    for fragment in fragments:
        joiner = separator if selected else ""
        remaining = SEARCH_QUERY_MAX_CHARS - len(selected) - len(joiner)
        if remaining <= 0:
            break
        candidate = selected + joiner + fragment[:remaining]
        try:
            selected = validate_search_query(
                candidate,
                reason_prefix=reason_prefix,
            ).value
            continue
        except ValueError:
            pass

        raw_terms: set[str] = set()
        cutoff = len(candidate)
        for match in _QUERY_BASE_TERM.finditer(candidate.casefold()):
            raw_terms.add(match.group(0))
            if len(raw_terms) > SEARCH_QUERY_MAX_TERMS:
                cutoff = match.start()
                break
        fragment_start = len(selected) + len(joiner)
        fragment_prefix = candidate[fragment_start:cutoff].rstrip()
        if not _QUERY_BASE_TERM.search(fragment_prefix):
            continue
        bounded = selected + joiner + fragment_prefix
        if bounded == selected:
            continue
        try:
            selected = validate_search_query(
                bounded,
                reason_prefix=reason_prefix,
            ).value
        except ValueError:
            # A punctuation-only fragment can have no legal non-empty prefix.
            # It contributes no retrieval value and is safely skipped.
            continue

    return validate_search_query(selected, reason_prefix=reason_prefix)


def bounded_search_query_terms(
    value: Any,
    *,
    allow_empty: bool = True,
    reason_prefix: str = "search_query",
) -> list[str]:
    return list(
        validate_search_query(
            value,
            allow_empty=allow_empty,
            reason_prefix=reason_prefix,
        ).terms
    )


def sparse_search_document_terms(
    values: Iterable[Any] | Any,
    *,
    max_terms: int = SEARCH_DOCUMENT_MAX_TERMS,
    max_terms_per_field: int = SEARCH_DOCUMENT_MAX_TERMS_PER_FIELD,
) -> list[str]:
    """Build one small, deterministic vocabulary for persistent indexes.

    Values are ordered semantic fields, not one serialized document. Each
    field receives a bounded exact-token plus Chinese 2/3/4-gram vocabulary,
    and the final merge is round-robin so a long summary cannot crowd out a
    title, tag, intent, or object key. Single-character Chinese postings and
    arbitrary 5-8 character substring expansion are deliberately excluded.
    """

    maximum = max(1, int(max_terms))
    per_field = max(1, int(max_terms_per_field))
    raw_values = (
        [values]
        if isinstance(values, (str, bytes, Mapping))
        or not isinstance(values, Iterable)
        else list(values)
    )
    field_terms = [
        _sparse_field_terms(_search_field_text(value), per_field)
        for value in raw_values
    ]
    field_terms = [terms for terms in field_terms if terms]
    result: list[str] = []
    seen: set[str] = set()
    for offset in range(per_field):
        for terms in field_terms:
            if offset >= len(terms):
                continue
            term = terms[offset]
            if term in seen:
                continue
            seen.add(term)
            result.append(term)
            if len(result) >= maximum:
                return result
    return result


def _search_field_text(value: Any) -> str:
    if isinstance(value, Mapping):
        return " ".join(
            text
            for item in value.values()
            if (text := _search_field_text(item))
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return " ".join(
            text
            for item in value
            if (text := _search_field_text(item))
        )
    return str(value or "")


def _sparse_field_terms(value: str, limit: int) -> list[str]:
    bases = [
        match.casefold()
        for match in _QUERY_BASE_TERM.findall(str(value).casefold())
        if match.strip()
    ]
    result: list[str] = []
    seen: set[str] = set()

    def append(term: str) -> bool:
        normalized = term.strip().casefold()
        if (
            len(normalized) < 2
            or len(normalized) > 80
            or normalized.isdigit()
            or normalized in _DOCUMENT_STOP_TERMS
            or normalized in seen
        ):
            return False
        seen.add(normalized)
        result.append(normalized)
        return len(result) >= limit

    cjk_bases: list[str] = []
    for base in bases:
        if _CJK_TERM.fullmatch(base):
            cjk_bases.append(base)
            if len(base) <= 8 and append(base):
                return result
        elif append(base):
            return result

    for width in (2, 3, 4):
        windows: list[str] = []
        window_seen: set[str] = set()
        max_start = max(
            (len(base) - width for base in cjk_bases),
            default=-1,
        )
        for start in range(max_start + 1):
            for base in cjk_bases:
                if start + width > len(base):
                    continue
                window = base[start : start + width]
                if (
                    window in seen
                    or window in window_seen
                    or window in _DOCUMENT_STOP_TERMS
                ):
                    continue
                window_seen.add(window)
                windows.append(window)
        remaining = limit - len(result)
        if remaining <= 0:
            break
        for window in _uniformly_sample(windows, remaining):
            if append(window):
                return result
    return result


def _uniformly_sample(values: list[str], limit: int) -> list[str]:
    if len(values) <= limit:
        return values
    if limit <= 1:
        return [values[len(values) // 2]] if values and limit == 1 else []
    return [
        values[round(index * (len(values) - 1) / (limit - 1))]
        for index in range(limit)
    ]


def _bounded_terms(raw_terms: list[str]) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()

    def append(term: str) -> None:
        if term and term not in seen and len(terms) < SEARCH_QUERY_MAX_TERMS:
            seen.add(term)
            terms.append(term)

    cjk_terms: list[str] = []
    for term in raw_terms:
        if _CJK_TERM.fullmatch(term):
            cjk_terms.append(term)
            if len(term) <= 8:
                append(term)
        else:
            append(term)

    for width in (2, 3, 4):
        windows: list[str] = []
        window_seen: set[str] = set()
        max_start = max(
            (len(term) - width for term in cjk_terms),
            default=-1,
        )
        for start in range(max_start + 1):
            for term in cjk_terms:
                if start + width > len(term):
                    continue
                window = term[start : start + width]
                if window in seen or window in window_seen:
                    continue
                window_seen.add(window)
                windows.append(window)
        remaining = SEARCH_QUERY_MAX_TERMS - len(terms)
        if remaining <= 0:
            break
        if len(windows) <= remaining:
            for window in windows:
                append(window)
            continue
        if remaining == 1:
            append(windows[len(windows) // 2])
        else:
            for index in range(remaining):
                sampled = round(index * (len(windows) - 1) / (remaining - 1))
                append(windows[sampled])
        break
    return terms


__all__ = [
    "SEARCH_QUERY_MAX_CHARS",
    "SEARCH_QUERY_MAX_TERMS",
    "SEARCH_DOCUMENT_MAX_TERMS",
    "SEARCH_DOCUMENT_MAX_TERMS_PER_FIELD",
    "SearchQueryContract",
    "bounded_search_query_terms",
    "sparse_search_document_terms",
    "validate_search_query",
]
