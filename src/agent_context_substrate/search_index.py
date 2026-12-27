"""SQLite FTS5 search index for knowledge-mode retrieval (issue #11, B2).

``data/index/search.sqlite`` holds wiki pages and atom groups in two FTS5 tables:

- ``trigram``: substring matching, so Korean particles/inflections and partial
  identifiers (``codex_cli_unavailable`` inside ``fallback_reason=...``) still match.
- ``word`` (unicode61): whole-word and prefix matching with BM25 ranking.

The index is derived data. It is rebuilt atomically (``rebuild-search-index``) and
records a fingerprint of its sources; when the fingerprint no longer matches the wiki
and atom files, ``search_knowledge`` ignores the index and stays purely lexical, so a
stale index can never hide new knowledge.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any
import contextlib
import hashlib
import json
import os
import sqlite3

from .retrieval_atoms import ATOM_SOURCES, atom_group_document, atom_group_snippet, load_atom_groups
from .retrieval_ids import encode_hit_id
from .retrieval_scoring import make_snippet
from .retrieval_types import RetrievalHit
from .wiki_pages import collect_durable_wiki_pages

SCHEMA_VERSION = 1
# Set to 0/false/off to stop pipelines from rebuilding the index automatically.
AUTO_REFRESH_ENV = "ACS_SEARCH_INDEX_AUTO"
RRF_K = 60
TRIGRAM_MIN_TERM = 3
MAX_CANDIDATES = 50


def search_index_path(project_root: Path) -> Path:
    return Path(project_root) / "data" / "index" / "search.sqlite"


@dataclass(frozen=True)
class SearchIndexStats:
    path: Path
    documents: int
    fingerprint: str


@cache
def fts5_trigram_available() -> bool:
    """Probe the SQLite build once per process, independently of any project."""
    try:
        with contextlib.closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("CREATE VIRTUAL TABLE probe USING fts5(body, tokenize='trigram')")
        return True
    except sqlite3.OperationalError:
        return False


def source_fingerprint(project_root: Path, wiki_root: Path) -> str:
    digest = hashlib.sha256()
    wiki_root = Path(wiki_root)
    for path in collect_durable_wiki_pages(wiki_root):
        stat = path.stat()
        digest.update(f"wiki\x1f{path.relative_to(wiki_root).as_posix()}\x1f{stat.st_mtime_ns}\x1f{stat.st_size}\n".encode())
    for filename, _, _ in ATOM_SOURCES:
        path = Path(project_root) / "data" / "atoms" / filename
        if path.exists():
            stat = path.stat()
            digest.update(f"atom\x1f{filename}\x1f{stat.st_mtime_ns}\x1f{stat.st_size}\n".encode())
    return digest.hexdigest()


def rebuild_search_index(project_root: Path | str, wiki_root: Path | str) -> SearchIndexStats:
    project_root = Path(project_root)
    wiki_root = Path(wiki_root)
    target = search_index_path(project_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    fingerprint = source_fingerprint(project_root, wiki_root)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    temporary.unlink(missing_ok=True)
    documents = list(_documents(project_root, wiki_root))
    try:
        with contextlib.closing(sqlite3.connect(temporary)) as connection:
            connection.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE documents (
                    doc_id INTEGER PRIMARY KEY,
                    key TEXT NOT NULL UNIQUE,
                    source_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    body TEXT NOT NULL,
                    extra TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE trigram USING fts5(title, body, tokenize='trigram');
                CREATE VIRTUAL TABLE word USING fts5(title, body, tokenize='unicode61 remove_diacritics 2');
                """
            )
            for doc_id, (payload, body, extra) in enumerate(documents, start=1):
                connection.execute(
                    "INSERT INTO documents VALUES (?, ?, ?, ?, ?, ?)",
                    (doc_id, payload["provenance"][0], payload["source_type"], json.dumps(payload, ensure_ascii=False),
                     body, json.dumps(extra, ensure_ascii=False)),
                )
                for table in ("trigram", "word"):
                    connection.execute(
                        f"INSERT INTO {table}(rowid, title, body) VALUES (?, ?, ?)", (doc_id, payload["title"], body)
                    )
            connection.executemany(
                "INSERT INTO meta VALUES (?, ?)",
                [
                    ("schema_version", str(SCHEMA_VERSION)),
                    ("fingerprint", fingerprint),
                    ("documents", str(len(documents))),
                    ("wiki_root", str(wiki_root.resolve())),
                ],
            )
            connection.commit()
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return SearchIndexStats(path=target, documents=len(documents), fingerprint=fingerprint)


@dataclass(frozen=True)
class IndexRefresh:
    """Outcome of an automatic refresh: fresh, rebuilt, disabled, unavailable or error."""

    status: str
    documents: int = 0
    detail: str = ""


def refresh_search_index(
    project_root: Path | str,
    wiki_root: Path | str | None = None,
    *,
    create: bool = True,
) -> IndexRefresh:
    """Rebuild the index when it is missing, stale or from an older schema; never raises.

    Called after pipelines change atoms or wiki pages. ``wiki_root`` defaults to the root
    recorded in the existing index, then to the project's configured wiki root. With
    ``create=False`` a missing index is left missing (status ``missing``), for callers
    that do not know which wiki the user searches. Failures are returned, not raised:
    search stays correct without the index (lexical fallback).
    """

    if os.environ.get(AUTO_REFRESH_ENV, "").strip().lower() in {"0", "false", "off", "no"}:
        return IndexRefresh(status="disabled", detail=f"{AUTO_REFRESH_ENV} is off")
    try:
        if not fts5_trigram_available():
            return IndexRefresh(status="unavailable", detail="sqlite lacks FTS5 trigram")
        project_root = Path(project_root)
        if not create and not search_index_path(project_root).exists():
            return IndexRefresh(status="missing")
        root = Path(wiki_root) if wiki_root is not None else recorded_wiki_root(project_root)
        if root is None:
            from .paths import HarnessPaths

            root = Path(HarnessPaths(project_root=project_root).wiki_root)
        if index_status(project_root, root) == "fresh":
            return IndexRefresh(status="fresh")
        stats = rebuild_search_index(project_root, root)
        return IndexRefresh(status="rebuilt", documents=stats.documents)
    except Exception as exc:  # noqa: BLE001 - derived index; must not fail the pipeline
        return IndexRefresh(status="error", detail=f"{type(exc).__name__}: {exc}")


def recorded_wiki_root(project_root: Path | str) -> Path | None:
    path = search_index_path(Path(project_root))
    meta = _read_meta(path) if path.exists() else None
    value = (meta or {}).get("wiki_root")
    return Path(value) if value else None


def index_status(project_root: Path | str, wiki_root: Path | str) -> str:
    """``missing``, ``incompatible`` (old schema), ``stale`` (sources changed) or ``fresh``."""

    path = search_index_path(Path(project_root))
    if not path.exists():
        return "missing"
    meta = _read_meta(path)
    if meta is None or meta.get("schema_version") != str(SCHEMA_VERSION):
        return "incompatible"
    if meta.get("fingerprint") != source_fingerprint(Path(project_root), Path(wiki_root)):
        return "stale"
    return "fresh"


def query_search_index(
    project_root: Path, terms: list[str], *, limit: int = MAX_CANDIDATES, rank_only: bool = False,
) -> list[list[RetrievalHit]]:
    """Ranked candidate lists. Project search needs IDs and provenance, never indexed body text."""

    path = search_index_path(project_root)
    rankings: list[list[RetrievalHit]] = []
    columns = "d.payload, NULL, NULL" if rank_only else "d.payload, d.body, d.extra"
    with contextlib.closing(_connect_read_only(path)) as connection:
        for table, match in (("trigram", _trigram_query(terms)), ("word", _word_query(terms))):
            if not match:
                continue
            rows = connection.execute(
                f"""
                SELECT {columns} FROM {table} JOIN documents d ON d.doc_id = {table}.rowid
                WHERE {table} MATCH ? ORDER BY bm25({table}, 2.0, 1.0) LIMIT ?
                """,
                (match, limit),
            ).fetchall()
            rankings.append([_row_hit(row, terms, rank) for rank, row in enumerate(rows, start=1)])
    return rankings


def fuse_rankings(rankings: list[list[RetrievalHit]], *, k: int = RRF_K) -> list[RetrievalHit]:
    """Reciprocal-rank fusion keyed by the hit's primary provenance.

    Each list contributes 1/(k + rank); the hit object kept is the first one seen, so
    lexical hits (passed first) keep their snippet and expandable payload.
    """

    scores: dict[str, float] = {}
    first: dict[str, RetrievalHit] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking, start=1):
            # A one-turn transcript has identical raw pointers for the whole
            # packet and its extract. They open different evidence, and only
            # the latter carries the answer's source clock and narrow scope.
            key = hit.provenance[0] if hit.provenance and not hit.turn_order else hit.hit_id
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            first.setdefault(key, hit)
    fused = [replace(hit, score=round(scores[key], 6)) for key, hit in first.items()]
    return sorted(fused, key=lambda hit: (-hit.score, hit.title, hit.hit_id))


def _documents(project_root: Path, wiki_root: Path):
    for path in collect_durable_wiki_pages(wiki_root):
        content = path.read_text(encoding="utf-8", errors="replace")
        rel_path = path.relative_to(wiki_root).as_posix()
        title = next(
            (line.strip()[2:].strip() for line in content.splitlines() if line.strip().startswith("# ")), path.stem
        )
        payload = {"source_type": "wiki", "source_path": rel_path, "title": title, "provenance": [f"wiki:{rel_path}"]}
        yield payload, content, {}
    for group in load_atom_groups(project_root).values():
        payload, body = atom_group_document(group)
        yield payload, body, {"text": group.text, "source_refs": group.source_refs, "occurrences": len(group.atom_ids)}


def _row_hit(row: tuple[str, str | None, str | None], terms: list[str], rank: int) -> RetrievalHit:
    payload: dict[str, Any] = json.loads(row[0])
    if row[1] is None or row[2] is None:
        snippet = ""
    elif payload["source_type"] == "atom":
        extra: dict[str, Any] = json.loads(row[2])
        snippet = atom_group_snippet(extra["text"], extra["source_refs"], extra["occurrences"], terms)
    else:
        snippet = make_snippet(row[1], terms)
    return RetrievalHit(
        hit_id=encode_hit_id(payload),
        source_type=str(payload["source_type"]),
        source_path=str(payload.get("source_path", "")),
        title=str(payload.get("title", "")),
        snippet=snippet,
        score=1.0 / rank,
        provenance=[str(item) for item in payload.get("provenance", [])],
        search_text=row[1],
    )


def _quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _trigram_query(terms: list[str]) -> str:
    return " OR ".join(_quote(term) for term in terms if len(term) >= TRIGRAM_MIN_TERM)


def _word_query(terms: list[str]) -> str:
    return " OR ".join(f"{_quote(term)}*" for term in terms)


def _connect_read_only(path: Path) -> sqlite3.Connection:
    """Open read-only via a properly escaped file URI (paths may contain '#', '?', '%', spaces, non-ASCII)."""

    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def _read_meta(path: Path) -> dict[str, str] | None:
    try:
        with contextlib.closing(_connect_read_only(path)) as connection:
            return dict(connection.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.DatabaseError:
        return None
