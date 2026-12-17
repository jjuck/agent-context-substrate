"""Keep the derived indexes (SQLite search index, TopicMap) in step with knowledge changes.

Both are rebuildable caches over sessions, atoms and wiki pages, so a refresh never
raises: a failure is reported and search keeps working from the source files.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import json
import os
import tempfile

from .search_index import IndexRefresh, recorded_wiki_root, refresh_search_index

# Set to 0/false/off to stop pipelines from rebuilding the topic map automatically.
TOPIC_MAP_AUTO_ENV = "ACS_TOPIC_MAP_AUTO"
DEFAULT_TOPIC_MAP_ID = "topic_map"
_OFF = {"0", "false", "off", "no"}


@dataclass(frozen=True)
class DerivedIndexRefresh:
    search_index: IndexRefresh
    topic_map: IndexRefresh

    def summary(self) -> str:
        return f"search_index={self.search_index.status} topic_map={self.topic_map.status}"

    def artifact_paths(self) -> dict[str, str]:
        paths: dict[str, str] = {}
        for name, refresh in (("search_index", self.search_index), ("topic_map", self.topic_map)):
            paths[f"{name}_status"] = refresh.status
            if refresh.detail:
                paths[f"{name}_detail"] = refresh.detail
        return paths


def topic_map_path(project_root: Path | str) -> Path:
    return Path(project_root) / "data" / "index" / f"{DEFAULT_TOPIC_MAP_ID}.json"


def refresh_topic_map(
    project_root: Path | str,
    wiki_root: Path | str | None = None,
    *,
    create: bool = True,
) -> IndexRefresh:
    """Rebuild ``data/index/topic_map.json`` (and its .md report); never raises.

    The map has no change fingerprint, so it is rebuilt whenever this is called. With
    ``create=False`` a missing map stays missing. Other ``topic_map*.json`` reports
    (custom ``--report-id``) are left alone.
    """

    if os.environ.get(TOPIC_MAP_AUTO_ENV, "").strip().lower() in _OFF:
        return IndexRefresh(status="disabled", detail=f"{TOPIC_MAP_AUTO_ENV} is off")
    try:
        from .topic_map import build_topic_map, render_topic_map_markdown

        project_root = Path(project_root)
        target = topic_map_path(project_root)
        if not create and not target.exists():
            return IndexRefresh(status="missing")
        topic_map = build_topic_map(project_root=project_root, wiki_root=_wiki_root(project_root, wiki_root))
        _atomic_write(target, json.dumps(topic_map.to_dict(), ensure_ascii=False, indent=2))
        _atomic_write(target.with_suffix(".md"), render_topic_map_markdown(topic_map))
        return IndexRefresh(status="rebuilt", documents=len(topic_map.nodes))
    except Exception as exc:  # noqa: BLE001 - derived index; must not fail the pipeline
        return IndexRefresh(status="error", detail=f"{type(exc).__name__}: {exc}")


def refresh_derived_indexes(
    project_root: Path | str,
    wiki_root: Path | str | None = None,
    *,
    create: bool = True,
) -> DerivedIndexRefresh:
    """Refresh the search index and the topic map after atoms, the ledger or wiki pages change."""

    return DerivedIndexRefresh(
        search_index=refresh_search_index(project_root, wiki_root, create=create),
        topic_map=refresh_topic_map(project_root, wiki_root, create=create),
    )


def _wiki_root(project_root: Path, wiki_root: Path | str | None) -> Path:
    if wiki_root is not None:
        return Path(wiki_root)
    recorded = recorded_wiki_root(project_root)
    if recorded is not None:
        return recorded
    from .paths import HarnessPaths

    return Path(HarnessPaths(project_root=project_root).wiki_root)


def _atomic_write(path: Path, text: str) -> None:
    # Readers glob topic_map*.json, so the temp name must not match that pattern.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
