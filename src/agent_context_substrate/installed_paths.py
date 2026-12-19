"""Find the installed ACS data and wiki when a command runs in another folder."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import os

from .claude_runtime_config import load_claude_runtime_config, resolve_claude_config_path
from .codex_runtime_config import load_codex_runtime_config


def resolve_project_root(explicit: str | None = None, *, cwd: Path | None = None) -> Path:
    """The given folder, else this folder when it holds ACS data, else the installed one."""

    if explicit:
        return Path(explicit).expanduser()
    here = cwd or Path.cwd()
    if _has_acs_data(here):
        return here
    for config in _installed_configs():
        value = str(config.get("project_root") or "").strip()
        if value and _has_acs_data(_expand(value)):
            return _expand(value)
    return here


def resolve_wiki_root(explicit: str | None, *, project_root: Path, default: Path | str) -> Path:
    """The given wiki, else WIKI_PATH, else the wiki of the installation that owns this data."""

    if explicit:
        return Path(explicit).expanduser()
    if os.environ.get("WIKI_PATH"):
        return Path(os.environ["WIKI_PATH"]).expanduser()
    for config in _installed_configs():
        owner, wiki = str(config.get("project_root") or ""), str(config.get("wiki_root") or "")
        if owner and wiki and _expand(owner).resolve(strict=False) == project_root.resolve(strict=False):
            return _expand(wiki)
    return Path(default).expanduser()


def _installed_configs() -> list[dict[str, Any]]:
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    return [
        load_claude_runtime_config(resolve_claude_config_path()),
        load_codex_runtime_config(codex_home / "plugins" / "agent-context-substrate"),
    ]


def _has_acs_data(folder: Path) -> bool:
    return (folder / "data" / "index").is_dir() or (folder / "data" / "exports").is_dir()


def _expand(value: str) -> Path:
    home = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(os.path.expandvars(value.replace("%USERPROFILE%", home))).expanduser()
