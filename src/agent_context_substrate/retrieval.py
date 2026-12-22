from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
import json
import sqlite3

from .atom_lifecycle import inactive_atom_refs
from .retrieval_atoms import find_atom_rows, search_atoms
from .search_index import fuse_rankings, index_status, query_search_index
from .paths import HarnessPaths
from .conversation_index import open_passage, search_conversations
from .retrieval_graph import (
    find_topic_map_edge as _find_topic_map_edge,
    find_topic_map_node as _find_topic_map_node,
    GraphFilter,
    search_topic_map as _search_topic_map,
)
from .retrieval_ids import decode_hit_id, encode_hit_id
from .retrieval_packets import search_packets as _search_packets
from .retrieval_recovery import (
    search_recovery_briefs as _search_recovery_briefs,
    search_recovery_packets as _search_recovery_packets,
)
from .retrieval_proposals import (
    search_promotions as _search_promotions,
    search_wiki_patches as _search_wiki_patches,
)
from .retrieval_scoring import (
    make_snippet as _make_snippet,
    rank_hits,
    score_text as _score_text,
    tokenize_query as _tokenize,
)
from .retrieval_sources import (
    load_json_list,
    load_json_object,
    load_jsonl_record,
    read_text_lossy,
)
from .retrieval_types import RetrievalHit, RetrievalHitDetail
from .safe_paths import is_safe_wiki_page_path
from .wiki_pages import collect_durable_wiki_pages


SEARCH_BACKENDS = ("auto", "hybrid", "lexical")
DEFAULT_BACKEND = "auto"


def search_knowledge(
    query: str,
    *,
    project_root: Path,
    wiki_root: Path,
    limit: int = 5,
    include_raw: bool = False,
    mode: str = "knowledge",
    graph_depth: int = 0,
    include_history: bool = False,
    as_of: str | None = None,
    backend: str = DEFAULT_BACKEND,
    graph_filter: GraphFilter | None = None,
    memory_project: str | None = None,
    memory_stage: str = "episodes",
    context_chars: int = 12000,
    context_tokens: int | None = None,
    diagnostics: dict | None = None,
) -> list[RetrievalHit]:
    """Search durable wiki, packet artifacts, summaries, topic map, and optionally raw messages.

    This is intentionally vectorless for the MVP: it provides deterministic,
    read-only retrieval with provenance so Hermes can use it as a RAG-like
    fallback while performing user requests.

    Atoms that an approved revision superseded, retracted or tombstoned are left out
    unless ``include_history`` is set; ``as_of`` evaluates that lifecycle at a past time.

    ``backend`` applies to knowledge mode: ``lexical`` scores files directly; ``hybrid``
    fuses that ranking with the SQLite FTS5 index (``rebuild-search-index``) by
    reciprocal rank, and falls back to lexical when the index is missing or stale;
    ``auto`` is ``hybrid`` when a fresh index exists.
    """
    if backend not in SEARCH_BACKENDS:
        raise ValueError(f"Unsupported retrieval backend: {backend!r}")
    project_root = Path(project_root)
    wiki_root = Path(wiki_root)
    terms = _tokenize(query)
    if not terms:
        return []

    normalized_mode = mode.strip().lower() if mode else "knowledge"
    if memory_project is not None:
        from .memory_search import search_memory

        if normalized_mode != "knowledge" or include_raw or include_history:
            raise ValueError("scoped search requires knowledge mode without --include-raw or --include-history")
        filters = graph_filter or GraphFilter()
        return search_memory(query, root=project_root, wiki=wiki_root, project=memory_project,
                             stage=memory_stage, limit=limit, backend=backend, filters=filters,
                             as_of=as_of or filters.as_of, context_chars=context_chars, context_tokens=context_tokens,
                             diagnostics=diagnostics)
    if normalized_mode not in {"knowledge", "graph", "recovery", "conversation"}:
        raise ValueError(f"Unsupported retrieval mode: {mode!r}")
    if normalized_mode == "conversation":
        return search_conversations(query, project_root=project_root, limit=max(0, limit))

    hits: list[RetrievalHit] = []
    if normalized_mode == "graph":
        graph_filter = replace(
            graph_filter or GraphFilter(),
            include_history=include_history or (graph_filter.include_history if graph_filter else False),
            as_of=as_of or (graph_filter.as_of if graph_filter else None),
        )
        hits.extend(_search_topic_map(terms, project_root, graph_depth=graph_depth, graph_filter=graph_filter))
        # Same settings as traversal, whether they came as arguments or inside graph_filter.
        hits = _drop_inactive_atom_hits(
            hits, project_root, include_history=graph_filter.include_history, as_of=graph_filter.as_of
        )
        return _current_pages(rank_hits(hits), project_root, wiki_root, include_history=graph_filter.include_history)[: max(0, limit)]
    if normalized_mode == "recovery":
        hits.extend(_search_recovery_briefs(terms, project_root))
        hits.extend(_search_recovery_packets(terms, project_root))
        return rank_hits(hits, source_priority_first=True)[: max(0, limit)]

    hits.extend(_search_wiki(terms, wiki_root))
    hits.extend(_search_packets(terms, project_root))
    atom_hits = search_atoms(terms, project_root)
    hits.extend(atom_hits)
    hits.extend(
        _without_atom_duplicates(
            _search_topic_map(
                terms, project_root, graph_filter=GraphFilter(include_history=include_history, as_of=as_of)
            ), atom_hits
        )
    )
    hits.extend(_search_promotions(terms, project_root, include_history=include_history))
    hits.extend(_search_wiki_patches(terms, project_root))
    if include_raw:
        hits.extend(_search_raw_messages(terms, project_root))

    hits = _drop_inactive_atom_hits(hits, project_root, include_history=include_history, as_of=as_of)
    ranked = rank_hits(hits)
    if backend != "lexical" and index_status(project_root, wiki_root) == "fresh":
        index_hits = [
            _drop_inactive_atom_hits(ranking, project_root, include_history=include_history, as_of=as_of)
            for ranking in query_search_index(project_root, terms)
        ]
        ranked = fuse_rankings([ranked, *index_hits])
    return _current_pages(ranked, project_root, wiki_root, include_history=include_history)[: max(0, limit)]


def _current_pages(hits, project_root, wiki_root, *, include_history):
    """Apply the same withdrawal policy after FTS fusion and graph traversal."""
    if include_history or not hits or not (project_root / "data/atoms/lifecycle.jsonl").exists():
        return hits
    from .wiki_review import stale_wiki_pages

    stale = stale_wiki_pages(HarnessPaths(project_root=project_root, wiki_root=wiki_root))
    if not stale:
        return hits
    refs = {"wiki_page:" + p.relative_to(wiki_root.resolve()).as_posix() for p in stale}
    return [h for h in hits
            if not (h.source_type == "wiki" and (wiki_root / h.source_path).resolve() in stale)
            and not any(ref in value for value in h.provenance for ref in refs)]


def _without_atom_duplicates(graph_hits: list[RetrievalHit], atom_hits: list[RetrievalHit]) -> list[RetrievalHit]:
    """Drop topic-map atom nodes already answered by a grouped atom hit (knowledge mode only)."""

    covered = {ref for hit in atom_hits for ref in hit.provenance}
    return [
        hit
        for hit in graph_hits
        if not (hit.source_type == "topic_map_node" and _hit_atom_refs(hit) <= covered)
    ]


def _drop_inactive_atom_hits(
    hits: list[RetrievalHit],
    project_root: Path,
    *,
    include_history: bool,
    as_of: str | None,
) -> list[RetrievalHit]:
    if include_history:
        return hits
    inactive = inactive_atom_refs(HarnessPaths(project_root=project_root), as_of=as_of)
    if not inactive:
        return hits
    return [hit for hit in hits if not _hit_atom_refs(hit) & inactive]


def _hit_atom_refs(hit: RetrievalHit) -> set[str]:
    refs: set[str] = set()
    for item in hit.provenance:
        if item.startswith("topic-map-node:"):
            refs.add(item.removeprefix("topic-map-node:"))
        elif item.startswith("topic-map-edge:"):
            endpoints = item.removeprefix("topic-map-edge:").rsplit(":", 1)[0]
            refs.update(endpoints.split("->", 1))
        elif item.startswith("topic-map-path:"):
            refs.update(item.removeprefix("topic-map-path:").split("->"))
        else:
            refs.add(item)
    return refs


def expand_hit(
    hit_id: str,
    *,
    project_root: Path,
    wiki_root: Path,
    memory_project: str | None = None,
    as_of: str | None = None,
    revision: int | None = None,
) -> RetrievalHitDetail:
    if memory_project is not None:
        from .memory_pointers import expand_memory

        return expand_memory(Path(project_root), memory_project, hit_id, as_of=as_of, revision=revision)
    if as_of is not None or revision is not None:
        raise ValueError("please specify --memory-project for scoped history")
    payload = decode_hit_id(hit_id)
    if payload.get("source_type") == "episode":
        raise ValueError("episode expansion requires --memory-project")
    source_type = str(payload["source_type"])
    source_path = str(payload.get("source_path", ""))
    project_root = Path(project_root)
    wiki_root = Path(wiki_root)

    if source_type == "wiki":
        path = _resolve_wiki_path(wiki_root, source_path)
        if (project_root / "data/atoms/lifecycle.jsonl").exists():
            from .wiki_review import stale_wiki_pages
            if path.resolve() in stale_wiki_pages(HarnessPaths(project_root=project_root, wiki_root=wiki_root)):
                raise ValueError("Wiki evidence was corrected or withdrawn; review the current sources")
        content = path.read_text(encoding="utf-8")
        hit = _hit_from_payload(payload, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={"source_type": source_type, "source_path": source_path},
        )

    if source_type == "atom":
        kind = str(payload.get("atom_kind", ""))
        rows = find_atom_rows(project_root, kind, [str(item) for item in payload.get("atom_ids", [])])
        if not rows:
            raise ValueError(f"Atom hit no longer matches {source_path}: {payload.get('atom_ids')}")
        content = "\n".join(json.dumps(row, ensure_ascii=False, indent=2) for row in rows)
        source_refs: list[str] = []
        for row in rows:
            source_refs.extend(str(ref) for ref in row.get("source_refs", []) or [] if str(ref) not in source_refs)
        hit = _hit_from_payload(payload, content=str(rows[0].get("text") or rows[0].get("name") or ""))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "atom_kind": kind,
                "content_key": payload.get("content_key", ""),
                "atom_ids": [row.get("atom_id") for row in rows],
                "source_refs": source_refs,
                "evidence_message_ids": sorted(
                    {int(item) for row in rows for item in row.get("evidence_message_ids", []) or []}
                ),
                "source_kinds": sorted({str(row.get("source_kind") or "unknown") for row in rows}),
            },
        )

    if source_type in {"packet", "unit_summary", "micro_summary", "recovery_packet"}:
        path = _resolve_project_path(project_root, source_path, source_type=source_type)
        payload_json = json.loads(path.read_text(encoding="utf-8"))
        content = json.dumps(payload_json, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(payload, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "packet_id": payload.get("packet_id", ""),
                "item_id": payload.get("item_id", ""),
            },
        )

    if source_type == "recovery_brief":
        path = _resolve_project_path(project_root, source_path, source_type=source_type)
        payload_json = json.loads(path.read_text(encoding="utf-8"))
        if payload_json.get("episode_recovery"):
            from .episode_recovery import outdated
            if outdated(project_root, payload_json):
                raise ValueError("episode brief is stale; rebuild after corrections")
        if payload.get("episode_id"):
            matches = [e for e in payload_json.get("episode_recovery", {}).get("episodes", [])
                       if e.get("id") == payload["episode_id"] and e.get("input_hash") == payload.get("input_hash")
                       and not e.get("superseded") and not e.get("withdrawn")]
            if len(matches) != 1:
                raise ValueError("episode no longer current")
            payload_json = matches[0]
        content = json.dumps(payload_json, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(payload, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "session_id": payload.get("session_id", ""),
                "packet_id": payload.get("packet_id", ""),
            },
        )

    if source_type == "topic_map_node":
        path = _resolve_project_path(project_root, source_path, source_type=source_type)
        node = _find_topic_map_node(path, str(payload.get("node_id", "")))
        content = json.dumps(node, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(payload, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "node_id": payload.get("node_id", ""),
                "node_type": payload.get("node_type", ""),
            },
        )

    if source_type == "topic_map_edge":
        path = _resolve_project_path(project_root, source_path, source_type=source_type)
        edge = _find_topic_map_edge(
            path,
            source=str(payload.get("edge_source", "")),
            target=str(payload.get("edge_target", "")),
            edge_type=str(payload.get("edge_type", "")),
        )
        content = json.dumps(edge, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(payload, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "edge_source": payload.get("edge_source", ""),
                "edge_target": payload.get("edge_target", ""),
                "edge_type": payload.get("edge_type", ""),
            },
        )

    if source_type == "topic_map_path":
        path_nodes = [str(item) for item in payload.get("path_nodes", []) if item]
        path_edges = [edge for edge in payload.get("path_edges", []) if isinstance(edge, dict)]
        content_payload = {
            "path_summary": str(payload.get("path_summary", "")),
            "path_nodes": path_nodes,
            "path_edges": path_edges,
        }
        content = json.dumps(content_payload, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(payload, content=str(payload.get("path_summary", "")))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "path_length": len(path_edges),
            },
        )

    if source_type == "promotion_candidate":
        path = _resolve_project_path(project_root, source_path, source_type=source_type)
        candidate = _find_json_list_item(path, "candidate_id", str(payload.get("candidate_id", "")))
        content = json.dumps(candidate, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(payload, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "candidate_id": payload.get("candidate_id", ""),
                "packet_id": payload.get("packet_id", ""),
            },
        )

    if source_type == "wiki_patch":
        path = _resolve_project_path(project_root, source_path, source_type=source_type)
        operation = _find_wiki_patch_operation(path, str(payload.get("patch_id", "")))
        content = json.dumps(operation, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(payload, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "patch_id": payload.get("patch_id", ""),
                "candidate_id": payload.get("candidate_id", ""),
                "packet_id": payload.get("packet_id", ""),
            },
        )

    if source_type == "applied_patch":
        path = _resolve_project_path(project_root, source_path, source_type=source_type)
        record = load_jsonl_record(path, int(payload.get("line_index", -1)))
        content = json.dumps(record, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(payload, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "line_index": payload.get("line_index", -1),
                "patch_id": payload.get("patch_id", ""),
                "candidate_id": payload.get("candidate_id", ""),
                "packet_id": payload.get("packet_id", ""),
            },
        )

    if source_type == "conversation":
        content = open_passage(str(payload.get("reference", "")), project_root=project_root)
        return RetrievalHitDetail(
            hit=_hit_from_payload(payload, content=_make_snippet(content, [])),
            content=content,
            metadata={"source_type": source_type, "source_path": source_path, "reference": payload.get("reference", "")},
        )

    if source_type == "raw_message":
        raise ValueError("Raw message expansion is disabled; use search snippets and provenance for raw hits")

    raise ValueError(f"Unknown retrieval hit source_type={source_type!r}")


def _search_wiki(terms: list[str], wiki_root: Path) -> list[RetrievalHit]:
    hits: list[RetrievalHit] = []
    if not wiki_root.exists():
        return hits
    for path in collect_durable_wiki_pages(wiki_root):
        content = read_text_lossy(path)
        score = _score_text(content, terms)
        if score <= 0:
            continue
        rel_path = path.relative_to(wiki_root).as_posix()
        title = _extract_markdown_title(content) or path.stem
        snippet = _make_snippet(content, terms)
        payload = {
            "source_type": "wiki",
            "source_path": rel_path,
            "title": title,
            "provenance": [f"wiki:{rel_path}"],
        }
        hits.append(
            RetrievalHit(
                hit_id=encode_hit_id(payload),
                source_type="wiki",
                source_path=rel_path,
                title=title,
                snippet=snippet,
                score=score,
                provenance=[f"wiki:{rel_path}"],
            )
        )
    return hits


def _search_raw_messages(terms: list[str], project_root: Path) -> list[RetrievalHit]:
    paths = HarnessPaths(project_root=project_root)
    db_path = paths.state_db_path
    if not db_path.exists():
        return []
    where = " OR ".join(["LOWER(m.content) LIKE ?" for _ in terms])
    params = [f"%{term}%" for term in terms]
    query = f"""
        SELECT m.id, m.session_id, m.role, m.content, s.title, s.source
        FROM messages m
        LEFT JOIN sessions s ON s.id = m.session_id
        WHERE {where}
        ORDER BY m.id DESC
        LIMIT 50
    """
    hits: list[RetrievalHit] = []
    try:
        with sqlite3.connect(db_path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(query, params).fetchall()
    except sqlite3.Error:
        return []
    for row in rows:
        content = str(row["content"] or "")
        score = _score_text(content, terms)
        if score <= 0:
            continue
        session_id = str(row["session_id"])
        message_id = int(row["id"])
        title = str(row["title"] or session_id)
        provenance = [f"hermes-session:{session_id}#messages={message_id}"]
        payload = {
            "source_type": "raw_message",
            "source_path": f"state.db:{session_id}:{message_id}",
            "session_id": session_id,
            "message_id": message_id,
            "title": title,
            "provenance": provenance,
        }
        hits.append(
            RetrievalHit(
                hit_id=encode_hit_id(payload),
                source_type="raw_message",
                source_path=f"state.db:{session_id}:{message_id}",
                title=title,
                snippet=_make_snippet(content, terms),
                score=score,
                provenance=provenance,
            )
        )
    return hits



def _find_json_list_item(path: Path, key: str, value: str) -> dict[str, object]:
    payload = load_json_list(path)
    if payload is None:
        raise ValueError(f"Expected JSON list in {path}")
    for item in payload:
        if isinstance(item, dict) and str(item.get(key, "")) == value:
            return item
    raise KeyError(f"Missing {key}={value!r} in {path}")


def _find_wiki_patch_operation(path: Path, patch_id: str) -> dict[str, object]:
    payload = load_json_object(path)
    if payload is None:
        raise ValueError(f"Expected wiki patch proposal object in {path}")
    for operation in payload.get("operations", []):
        if isinstance(operation, dict) and str(operation.get("patch_id", "")) == patch_id:
            return operation
    raise KeyError(f"Missing patch_id={patch_id!r} in {path}")

def _extract_markdown_title(content: str) -> str | None:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return None


def _hit_from_payload(payload: dict[str, Any], *, content: str) -> RetrievalHit:
    return RetrievalHit(
        hit_id=encode_hit_id(payload),
        source_type=str(payload["source_type"]),
        source_path=str(payload.get("source_path", "")),
        title=str(payload.get("title", "")),
        snippet=content[:240],
        score=0.0,
        provenance=[str(item) for item in payload.get("provenance", []) if item],
    )


_PROJECT_SOURCE_PREFIXES = {
    "recovery_brief": ("data", "exports", "recovery"),
    "recovery_packet": ("data", "exports", "context_packets"),
    "packet": ("data", "exports", "context_packets"),
    "unit_summary": ("data", "exports", "context_packets"),
    "micro_summary": ("data", "exports", "context_packets"),
    "topic_map_node": ("data", "index"),
    "topic_map_edge": ("data", "index"),
    "promotion_candidate": ("data", "promotions"),
    "wiki_patch": ("data", "wiki_patches"),
    "applied_patch": ("data", "wiki_patches"),
}


def _resolve_wiki_path(wiki_root: Path, value: str) -> Path:
    resolved = _resolve_child_path(wiki_root, value, "wiki")
    if not is_safe_wiki_page_path(resolved, wiki_root.resolve()):
        raise ValueError(f"Unsafe wiki path: {value!r}")
    return resolved


def _resolve_project_path(project_root: Path, value: str, *, source_type: str) -> Path:
    path = Path(value)
    allowed_prefix = _PROJECT_SOURCE_PREFIXES.get(source_type)
    if allowed_prefix is None:
        raise ValueError(f"Unsupported project source_type: {source_type!r}")
    if tuple(path.parts[: len(allowed_prefix)]) != allowed_prefix:
        raise ValueError(f"Unsafe project path for {source_type}: {value!r}")
    resolved = _resolve_child_path(project_root, value, "project")
    allowed_root = (project_root.resolve() / Path(*allowed_prefix)).resolve()
    try:
        resolved.relative_to(allowed_root)
    except ValueError as exc:
        raise ValueError(f"Unsafe project path for {source_type}: {value!r}") from exc
    return resolved


def _resolve_child_path(root: Path, value: str, label: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Unsafe {label} path: {value!r}")
    resolved_root = root.resolve()
    resolved = (resolved_root / path).resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"Unsafe {label} path: {value!r}") from exc
    return resolved
