"""Mask absolute local paths in prose shared by summaries and model requests."""

from __future__ import annotations

import re


_MARKER = "<REDACTED_LOCAL_PATH>"
_TOKEN_START = r"""(?<![^\s(\[{<>=,:;#'"\x60-])"""
_LOCAL_ROOT = (
    r"""(?:[A-Za-z]:[\\/]+|(?i:file:)[\\/]+(?:[A-Za-z]:[\\/]+)?"""
    # UNC shares, device paths, and literal copies of JSON-escaped paths.
    r"""|(?:\\{2,}|//)(?:[?.][\\/]+(?:[A-Za-z]:[\\/]+)?|[^\\/\s"'<>|]+[\\/]+)"""
    r"""|/(?=[^/\s,;:'"<>\x60|)\]}]))"""
)
_NEXT_PATH = (
    r"""[ \t]+(?:(?i:back[ \t]+to|and|or|to|into|from|then|versus|vs\.?|->|=>|→|및)[ \t]+)?"""
    rf"""(?:\\?["'\x60])?{_LOCAL_ROOT}"""
)
_BARE_GAP = rf"""(?!(?:{_NEXT_PATH}|[ \t]+(?:&&[ \t]|[A-Za-z_][\w-]*[ \t]*[=:]))) ++"""
_BARE_PART = (
    r"""(?:\\[ \t,;:'"<>\x60|()\[\]{}]|\([^()\r\n]*\)"""
    rf"""|{_BARE_GAP}|(?!:(?=\s|\d+\b|$))[^ \r\n\t,;'"<>\x60|)\]}}])"""
)
_PATH_OR_URL = re.compile(
    rf"""(?P<url>{_TOKEN_START}(?<![-A-Za-z0-9+.])(?i:(?!file:)[A-Za-z][A-Za-z0-9+.-]*://)"""
    rf"""(?:(?![,;]{_LOCAL_ROOT})[^\s<>'"\x60])++)"""
    rf"""|(?P<quote>\\?["'\x60]){_LOCAL_ROOT}[^\r\n]*?(?P=quote)"""
    rf"""|{_TOKEN_START}{_LOCAL_ROOT}{_BARE_PART}*+"""
)


def redact_local_paths(text: str) -> str:
    """Keep explicit delimiters and links while masking local path contents."""
    return _PATH_OR_URL.sub(_replace_path, text)


def _replace_path(match: re.Match[str]) -> str:
    if match.group("url") is not None:
        return match.group()
    if quote := match.group("quote"):
        return f"{quote}{_MARKER}{quote}"
    # For bare paths, a space may be part of the filename. Keep masking through
    # spaces until there is an explicit separator or another path begins.
    value = match.group()
    return _MARKER + value[len(value.rstrip(" \t.?!。！？")) :]
