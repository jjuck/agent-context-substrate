from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath, PureWindowsPath
import re

_SAFE_STEM_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def recorded_workspace_path(value: object) -> PureWindowsPath | PurePosixPath | None:
    """Parse a local or foreign workspace without accessing the recorded filesystem.

    Only drive and UNC spellings can shed the Windows extended-length prefix.
    This is not an authorization check. Local access must also resolve redirects.
    """
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        return None
    if value.startswith("/") and not value.startswith("//"):
        path = PurePosixPath(value)
    else:
        text = value.replace("/", "\\")
        if text[:8].lower() == "\\\\?\\unc\\":
            text = "\\\\" + text[8:]
        elif text.startswith("\\\\?\\"):
            text = text[4:]
            if not re.match(r"^[A-Za-z]:\\", text):
                return None
        if text.startswith(("\\\\.\\", "\\\\?\\")):
            return None
        path = PureWindowsPath(text)
        # Extended paths can refer to names which lose a trailing space or
        # dot when opened without the prefix. Never conflate these names.
        if any(":" in part or part.endswith((" ", ".")) for part in path.parts[1:]):
            return None
    return path if path.is_absolute() and ".." not in path.parts else None


def safe_artifact_stem(value: str, *, label: str = "artifact id") -> str:
    """Return a conservative filename stem or raise ValueError.

    Artifact identifiers often originate from session ids, packet ids, or CLI
    report ids. Treat them as untrusted before joining with output directories:
    reject absolute paths, path separators, parent traversal, empty values, and
    shell/metacharacter-heavy strings.
    """

    stem = str(value).strip()
    path = Path(stem)
    if (
        not stem
        or path.is_absolute()
        or ".." in path.parts
        or "/" in stem
        or "\\" in stem
        or not _SAFE_STEM_PATTERN.fullmatch(stem)
    ):
        raise ValueError(f"Unsafe {label}: {value!r}")
    return stem


def safe_child_path(directory: Path, stem: str, suffix: str, *, label: str = "artifact id") -> Path:
    safe_stem = safe_artifact_stem(stem, label=label)
    base = Path(directory)
    path = base / f"{safe_stem}{suffix}"
    resolved_base = base.resolve()
    resolved_path = path.resolve()
    try:
        resolved_path.relative_to(resolved_base)
    except ValueError as exc:
        raise ValueError(f"Unsafe {label}: {stem!r}") from exc
    return path


def is_safe_project_artifact_path(path: Path, project_root: Path, *relative_root_parts: str) -> bool:
    """Return True when an artifact path resolves under an allowed project subdirectory."""

    return next(safe_project_artifacts([path], project_root, *relative_root_parts), None) is not None


def safe_project_artifacts(
    paths: Iterable[Path], project_root: Path, *relative_root_parts: str,
) -> Iterator[Path]:
    """Resolve the directory once per traversal, and still check every file."""
    if not relative_root_parts:
        return
    try:
        root = Path(project_root).resolve()
        allowed = Path(project_root).joinpath(*relative_root_parts).resolve()
        if not allowed.is_relative_to(root):
            return
    except (OSError, RuntimeError, ValueError):
        return
    for path in paths:
        try:
            resolved = Path(path).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved.is_relative_to(allowed):
            yield path


def is_safe_wiki_page_path(path: Path, wiki_root: Path) -> bool:
    """Return True when a wiki page is readable and stays inside the human wiki boundary."""

    candidate = Path(path)
    if candidate.suffix != ".md":
        return False
    try:
        root = Path(wiki_root).resolve()
        resolved = candidate.resolve()
        parts = resolved.relative_to(root).parts
    except (OSError, ValueError):
        return False
    if not parts:
        return False
    # A vault may contain the ACS workspace. Its migration copies are historical
    # inputs, never live pages. A comparison rooted at shadow/wiki still works.
    for i, name in enumerate(parts):
        if name.casefold() == "data" and i + 1 < len(parts) and parts[i + 1].casefold() == "migrations":
            return False
    return not any(part.startswith(".") for part in parts) and parts[0] not in {"_system", "90 보관"}


def safe_wiki_target_path(*, wiki_root: Path, target: str) -> Path | None:
    """Resolve a reviewable wiki patch target or return None when unsafe."""

    target_path = Path(target)
    if target_path.is_absolute() or ".." in target_path.parts:
        return None
    root = Path(wiki_root).resolve()
    resolved = (root / target_path).resolve()
    if not is_safe_wiki_page_path(resolved, root):
        return None
    return resolved
