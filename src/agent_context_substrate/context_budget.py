"""Opt-in local context limits. Estimates are separate from provider accounting."""

from __future__ import annotations

import json
from dataclasses import replace

PROFILES = {"standard": 1500, "deep": 4000}


def estimate(text: str) -> int:
    # Count non-ASCII characters individually rather than dividing Korean by four.
    ascii_count = sum(char.isascii() for char in text)
    return len(text) - ascii_count + (ascii_count + 3) // 4


def clip(text: str, tokens: int) -> str:
    if estimate(text) <= tokens:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate(text[:mid] + "…") <= tokens:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + "…" if lo else ""


def fit_hits(hits, profile: str):
    """Preserve complete addresses and source references, clipping only the excerpt."""
    budget = PROFILES[profile]
    result = []
    for hit in hits:
        size = estimate(json.dumps(replace(hit, snippet="").to_dict(), ensure_ascii=False, indent=2)) + 32
        if budget <= size:
            continue
        snippet = clip(hit.snippet, budget - size)
        while snippet and estimate(json.dumps(snippet, ensure_ascii=False)) + size > budget:
            snippet = clip(snippet, estimate(snippet) * 3 // 4)
        if not snippet:
            continue
        result.append(replace(hit, snippet=snippet))
        budget -= size + estimate(json.dumps(snippet, ensure_ascii=False))
    return result
