"""Opt-in routing for a single project; global search keeps its existing semantics."""

from __future__ import annotations

import json
from pathlib import Path

from .memory_pointers import _hit, _version, expand_memory
from .retrieval_scoring import make_snippet, tokenize_query
from .retrieval_types import RetrievalHit


def legacy_hits(query: str, root: Path, wiki: Path, project: str, limit: int = 5) -> list[RetrievalHit]:
    """Retain legacy ranking, never its cross-workspace snippets or merged provenance."""
    from .retrieval import search_knowledge

    if limit <= 0:
        return []
    terms = tokenize_query(query)
    version = _version(root, project, None, None)
    if not version:
        return []
    hits = []
    seen = set()
    for candidate in search_knowledge(query, project_root=root, wiki_root=wiki, limit=max(50, limit)):
        if candidate.source_type != "atom":
            continue
        detail = expand_memory(root, project, candidate.hit_id)
        if not detail.content:
            continue
        meta = detail.metadata
        key = meta["episode_id"]
        if key in seen or meta["revision"] != version["revision"]:
            continue
        seen.add(key)
        text = " ".join(str(row.get("content") or "") for row in json.loads(detail.content))
        hits.append(
            RetrievalHit(
                _hit(project, key, meta["revision"]),
                "episode",
                "",
                version["tasks"][meta["tasks"][0]]["title"],
                make_snippet(text, terms),
                candidate.score,
                [f"episode:{key}", *meta["provenance"], f"session:{meta['session_id']}", "route:legacy"],
            )
        )
        if len(hits) >= limit:
            break
    return hits


def routed_search(query: str, root: Path, wiki: Path, project: str, limit: int) -> list[RetrievalHit]:
    from .migration import Migration
    from .retrieval import search_knowledge

    migration = Migration(root, wiki, project)
    route = migration.route()
    if route == "legacy":
        return legacy_hits(query, migration.root, migration.wiki, project, limit)
    return search_knowledge(
        query,
        project_root=migration.root,
        wiki_root=migration.wiki,
        memory_project=project,
        backend="lexical",
        limit=limit,
    )
