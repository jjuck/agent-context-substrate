"""Shared boundaries for the read-only console."""

import re
import stat
from pathlib import Path

from .llm_runtime import LLMInputSafetyOptions, sanitize_llm_text


def check(path: Path, base: Path) -> Path:
    """Reject traversal, links (including Windows junctions) and alternate streams."""
    path, base = path.absolute(), base.absolute()
    if not path.is_relative_to(base) or ".." in path.parts:
        raise PermissionError("outside console scope")
    candidate = base
    for part in ("", *path.relative_to(base).parts):
        candidate = candidate / part
        if ":" in candidate.name:
            raise PermissionError("invalid path")
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError("linked path")
    if not path.resolve().is_relative_to(base.resolve()):
        raise PermissionError("outside console scope")
    return path


_QUOTED = re.compile(
    r"""(?i)(\b[\w-]*(?:password|token|secret|api[_-]?key|credential)[\w-]*["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;]+)"""
)


def mask(text: str) -> str:
    return sanitize_llm_text(_QUOTED.sub(r"\1<REDACTED_SECRET>", text), safety=LLMInputSafetyOptions())
