from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any


SEARCH_QUERY_MAX_CHARS = 2_000
SEARCH_QUERY_MAX_TERMS = 24

_QUERY_BASE_TERM = re.compile(r"[a-z0-9_.+#-]+|[\u4e00-\u9fff]+")
_CJK_TERM = re.compile(r"[\u4e00-\u9fff]+")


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
    "SearchQueryContract",
    "bounded_search_query_terms",
    "validate_search_query",
]
