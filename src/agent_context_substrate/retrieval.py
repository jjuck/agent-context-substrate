from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
import json
import sqlite3

from .atom_lifecycle import inactive_atom_refs
from .knowledge_relevance import KnowledgeQuery, component_questions, merge_question_hits, rank_knowledge_hits
from .retrieval_atoms import (
    atom_row_text, is_current_indexed_atom, load_atom_groups, matching_atom_rows, read_atom_sources, search_atoms,
)
from .search_index import fuse_rankings, index_status, query_search_index
from .workspace_evidence import RevisionGroups, WorkspaceFilter
from .paths import HarnessPaths
from .conversation_index import open_passage_with_address, search_conversations
from .retrieval_graph import (
    ensure_current_topic_map_hit,
    GraphFilter,
    search_topic_map as _search_topic_map,
)
from .retrieval_ids import decode_hit_id, encode_hit_id
from .retrieval_packets import (
    WorkspaceTurns, packet_is_current, search_packets as _search_packets, summary_address, turn_digest,
    turn_is_current, verify_packet_address,
)
from .models import ContextPacket
from .retrieval_recovery import (
    brief_address,
    replaced_by_episodes,
    search_recovery_briefs as _search_recovery_briefs,
    search_recovery_packets as _search_recovery_packets,
)
from .retrieval_proposals import (
    find_applied_patch_record,
    ProposalVisibility,
    proposal_digest,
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
    read_text_lossy,
)
from .retrieval_types import RetrievalHit, RetrievalHitDetail
from .safe_paths import is_safe_wiki_page_path
from .wiki_pages import collect_durable_wiki_pages
from .withdrawals import WithdrawnSession, reviewed_evidence, withdrawn_sources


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
    per_session: int | None = None,
    workspace: str | Path | None = None,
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
    ``auto`` is ``hybrid`` when a fresh index exists. Both backends rank candidates
    by query term coverage and check for supporting dates or identifiers when required.

    An explicit workspace restricts results to matching conversation passages
    or reproducible request summaries. Wiki pages and the global FTS index
    cannot prove that membership and are skipped even for the hybrid backend.
    """
    if backend not in SEARCH_BACKENDS:
        raise ValueError(f"Unsupported retrieval backend: {backend!r}")
    project_root = Path(project_root)
    wiki_root = Path(wiki_root)
    normalized_mode = mode.strip().lower() if mode else "knowledge"
    if workspace is not None and (
        normalized_mode not in {"knowledge", "conversation"} or include_raw or memory_project is not None
    ):
        raise ValueError("--workspace requires knowledge or conversation mode without raw or project routing")
    scope = WorkspaceFilter(workspace) if workspace is not None else None
    if per_session is not None and (normalized_mode != "conversation" or per_session < 1):
        raise ValueError("per_session requires conversation mode and a positive number")
    terms = _tokenize(query)
    if not terms:
        return []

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
        return search_conversations(
            query, project_root=project_root, limit=max(0, limit), include_history=include_history,
            per_session=per_session, as_of=as_of, workspace=workspace,
        )

    hits: list[RetrievalHit] = []
    if normalized_mode == "graph":
        graph_filter = replace(
            graph_filter or GraphFilter(),
            include_history=include_history or (graph_filter.include_history if graph_filter else False),
            as_of=as_of or (graph_filter.as_of if graph_filter else None),
        )
        hits.extend(_search_topic_map(
            terms, project_root, wiki_root=wiki_root, graph_depth=graph_depth, graph_filter=graph_filter,
        ))
        # Same settings as traversal, whether they came as arguments or inside graph_filter.
        if not graph_filter.include_history:
            hits = _drop_inactive_atom_hits(
                hits, inactive_atom_refs(HarnessPaths(project_root=project_root), as_of=graph_filter.as_of)
            )
        return _current_pages(
            rank_hits(hits), project_root, wiki_root,
            include_history=graph_filter.include_history, as_of=graph_filter.as_of,
        )[: max(0, limit)]
    paths = HarnessPaths(project_root=project_root)
    if normalized_mode == "recovery":
        retired = {} if include_history else withdrawn_sources(paths, as_of=as_of)
        hits.extend(_search_recovery_briefs(terms, project_root, retired=retired, include_history=include_history))
        hits.extend(_search_recovery_packets(terms, project_root, retired=retired))
        return rank_hits(hits, source_priority_first=True)[: max(0, limit)]

    relevance = KnowledgeQuery.parse(query, include_history=include_history or as_of is not None)
    terms = relevance.terms
    if not terms:
        return []
    turn_sources: dict[str, str] = {}
    history = include_history or as_of is not None
    if scope is not None:
        retired = {} if include_history else withdrawn_sources(paths, as_of=as_of)
    else:
        sources = read_atom_sources(project_root)
        retired, inactive = ({}, set()) if include_history else reviewed_evidence(paths, as_of=as_of, sources=sources)
    hints = None
    if not history and not include_raw and (relevance.localized_project or relevance.short_name):
        from .wiki_evidence import finalized_exports

        exports = {sid: raw for sid, raw, _, _ in finalized_exports(project_root)}
        original = relevance
        relevance, hints = relevance.infer_workspace(exports, set(retired), scope)
        if relevance.inferred_name and scope is None and exports.keys() - hints.labels.keys():
            # A short folder name must not hide a direct answer recorded in
            # a different checkout. Check current turns, never aggregate IDs.
            subject = relevance.signals.subject
            direct = _search_packets(
                terms, project_root, retired=retired, subject=subject,
                workspaces=original.workspaces, turn_sources=turn_sources,
            )
            if any(hit.turn_order and turn_sources.get(hit.source_path) not in hints.labels
                   and (subject.search(hit.title) or subject.search(hit.search_text or "")) for hit in direct):
                relevance, hints = original, None
                hits.extend(direct)
    verified = scope or (hints.scope if hints else None)
    selected = WorkspaceTurns(project_root, verified) if verified else None
    if not hits:
        hits.extend(_search_packets(
            terms, project_root, retired=retired, subject=relevance.signals.subject,
            workspaces=relevance.workspaces, turn_sources=turn_sources, workspace_turns=selected,
            session_hints=hints.labels if hints else None,
        ))
    if scope is not None:
        results = _rank_candidates(
            query, relevance, rank_hits(hits), history=history, limit=limit,
            groups=RevisionGroups(project_root, turn_sources),
        )
        if not selected.unchanged({turn_sources[hit.source_path] for hit in results}):
            return []
        return scope.bind_hits(results)
    hits.extend(_search_wiki(terms, wiki_root))
    atom_groups = load_atom_groups(project_root, sources=sources)
    atom_hits = search_atoms(terms, project_root, groups=atom_groups)
    hits.extend(atom_hits)
    hits.extend(_search_topic_map(
        terms, project_root, wiki_root=wiki_root, graph_filter=GraphFilter(include_history=include_history, as_of=as_of),
        atom_sources=sources, reviewed=(retired, inactive),
        covered_nodes={ref for hit in atom_hits for ref in hit.provenance},
    ))
    hits.extend(_search_promotions(terms, project_root, include_history=include_history, as_of=as_of))
    hits.extend(_search_wiki_patches(terms, project_root, include_history=include_history, as_of=as_of))
    if include_raw:
        hits.extend(_search_raw_messages(terms, project_root, retired=retired))

    # Lexical and both FTS rankings belong to one request. Apply the same
    # approval view to all of them, then reload on the next request.
    ranked = rank_hits(_drop_inactive_atom_hits(hits, inactive))
    if backend != "lexical" and index_status(project_root, wiki_root) == "fresh":
        index_hits = [
            _drop_inactive_atom_hits(
                [hit for hit in ranking if hit.source_type != "atom" or is_current_indexed_atom(hit, atom_groups)],
                inactive,
            )
            for ranking in query_search_index(project_root, terms)
        ]
        ranked = fuse_rankings([ranked, *index_hits])
    ranked = _current_pages(ranked, project_root, wiki_root, include_history=include_history, as_of=as_of)
    results = _rank_candidates(
        query, relevance, ranked, history=history, limit=limit, groups=RevisionGroups(project_root, turn_sources),
    )
    if selected and not selected.unchanged({turn_sources[h.source_path] for h in results if h.turn_order}):
        return []
    return results


def _rank_candidates(
    query: str, relevance: KnowledgeQuery, ranked: list[RetrievalHit], *, history: bool, limit: int, groups: RevisionGroups,
) -> list[RetrievalHit]:
    questions = ((query, relevance),) if history else component_questions(query, relevance)
    return merge_question_hits([
        rank_knowledge_hits(intent, ranked, history=history, limit=max(0, limit), groups=groups)
        for _, intent in questions
    ], limit=limit)


def _current_pages(hits, project_root, wiki_root, *, include_history, as_of=None):
    """Apply the same withdrawal policy after FTS fusion and graph traversal."""
    if include_history or not any(
        hit.source_type == "wiki" or any("wiki_page:" in ref for ref in hit.provenance) for hit in hits
    ) or not (project_root / "data/atoms/lifecycle.jsonl").exists():
        return hits
    from .wiki_review import stale_wiki_pages

    stale = stale_wiki_pages(HarnessPaths(project_root=project_root, wiki_root=wiki_root), as_of=as_of)
    if not stale:
        return hits
    refs = {"wiki_page:" + p.relative_to(wiki_root.resolve()).as_posix() for p in stale}
    return [h for h in hits
            if not (h.source_type == "wiki" and (wiki_root / h.source_path).resolve() in stale)
            and not any(ref in value for value in h.provenance for ref in refs)]


def _drop_inactive_atom_hits(hits: list[RetrievalHit], inactive: set[str]) -> list[RetrievalHit]:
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
    workspace: str | Path | None = None,
    as_of: str | None = None,
    revision: int | None = None,
    include_history: bool = False,
) -> RetrievalHitDetail:
    if memory_project is not None:
        if workspace is not None:
            raise ValueError("--workspace and --memory-project cannot be combined")
        if include_history:
            raise ValueError("Use --as-of for scoped history")
        from .memory_pointers import expand_memory

        return expand_memory(Path(project_root), memory_project, hit_id, as_of=as_of, revision=revision)
    if as_of is not None or revision is not None:
        raise ValueError("please specify --memory-project for scoped history")
    payload = decode_hit_id(hit_id)
    if payload.get("workspace_required") and workspace is None:
        raise ValueError("Repeat --workspace to open a workspace search result")
    scope = WorkspaceFilter(workspace) if workspace is not None else None
    if scope and not (payload.get("source_type") == "conversation" or (
        payload.get("source_type") == "micro_summary" and "turn_digest" in payload
    )):
        raise ValueError("This result has no workspace-verifiable source")
    if payload.get("source_type") == "episode":
        raise ValueError("episode expansion requires --memory-project")
    source_type = str(payload["source_type"])
    source_path = str(payload.get("source_path", ""))
    project_root = Path(project_root)
    wiki_root = Path(wiki_root)
    if source_type in {"topic_map_node", "topic_map_edge", "topic_map_path"}:
        # A hit saved before a review is not proof that its source is still active.
        refs = _hit_atom_refs(_hit_from_payload(payload, content=""))
        refs.update(str(payload.get(key, "")) for key in ("node_id", "edge_source", "edge_target"))
        refs.update(str(node) for node in payload.get("path_nodes", []))
        if not include_history and refs & inactive_atom_refs(HarnessPaths(project_root=project_root)):
            raise ValueError("Evidence was corrected or withdrawn. Use --include-history for history.")
        path = _resolve_project_path(project_root, source_path, source_type=source_type)
        payload, record = ensure_current_topic_map_hit(
            path, project_root, wiki_root, payload, include_history=include_history,
        )
        content = json.dumps(record, ensure_ascii=False, indent=2)
        if source_type == "topic_map_path":
            extra = {"path_length": len(record["path_edges"])}
            snippet = record["path_summary"]
        else:
            fields = ("node_id", "node_type") if source_type == "topic_map_node" else (
                "edge_source", "edge_target", "edge_type",
            )
            extra = {key: payload[key] for key in fields}
            snippet = _make_snippet(content, _tokenize(content)[:1])
        return RetrievalHitDetail(
            hit=_hit_from_payload(payload, content=snippet),
            content=content,
            metadata={"source_type": source_type, "source_path": source_path, **extra},
        )

    if source_type == "wiki":
        path = _resolve_wiki_path(wiki_root, source_path)
        if not include_history and (project_root / "data/atoms/lifecycle.jsonl").exists():
            from .wiki_review import stale_wiki_pages
            if path.resolve() in stale_wiki_pages(HarnessPaths(project_root=project_root, wiki_root=wiki_root)):
                raise ValueError("Wiki evidence was corrected or withdrawn; review the current sources")
        content = path.read_text(encoding="utf-8")
        # The same page can be republished under a corrected heading.
        current = _wiki_address(source_path, content)
        hit = _hit_from_payload(current, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={"source_type": source_type, "source_path": source_path},
        )

    if source_type == "atom":
        kind = str(payload.get("atom_kind", ""))
        rows = matching_atom_rows(project_root, payload)
        if not rows:
            raise ValueError(f"Atom hit no longer matches {source_path}: {payload.get('atom_ids')}")
        if not include_history:
            inactive = inactive_atom_refs(HarnessPaths(project_root=project_root))
            if any(f"{kind}:{row['atom_id']}" in inactive for row in rows):
                raise ValueError("Evidence was corrected or withdrawn. Use --include-history for history.")
        content = "\n".join(json.dumps(row, ensure_ascii=False, indent=2) for row in rows)
        source_refs: list[str] = []
        for row in rows:
            source_refs.extend(str(ref) for ref in row.get("source_refs", []) or [] if str(ref) not in source_refs)
        current_ids = [str(row["atom_id"]) for row in rows]
        current_text = atom_row_text(kind, rows[0])
        current_payload = {
            **payload, "atom_ids": current_ids, "title": f"{kind}: {current_text[:80]}",
            "provenance": [*(f"{kind}:{atom_id}" for atom_id in current_ids), *source_refs],
        }
        if isinstance(payload.get("atom_digests"), dict):
            current_payload["atom_digests"] = {atom_id: payload["atom_digests"][atom_id] for atom_id in current_ids}
        hit = _hit_from_payload(current_payload, content=current_text)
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
        if source_type == "recovery_packet" and not include_history and replaced_by_episodes(project_root, path):
            raise ValueError("Recovery packet was replaced by an episode brief. Search again for current evidence.")
        payload_json = json.loads(path.read_text(encoding="utf-8"))
        try:
            packet = ContextPacket.from_dict(payload_json)
        except (KeyError, AttributeError, TypeError, ValueError):
            raise ValueError("Invalid context packet. Search again for current evidence.") from None
        retired = {} if include_history else withdrawn_sources(HarnessPaths(project_root=project_root))
        if "turn_digest" in payload:
            if scope is not None:
                if not packet.turn_summaries:
                    raise ValueError("Invalid workspace request summary")
                session = packet.turn_summaries[0].session_id
                if not isinstance(session, str):
                    raise ValueError("Invalid workspace session")
                selected = WorkspaceTurns(project_root, scope, session=session)
                if not selected.accepts(packet) or not selected.unchanged({session}):
                    raise ValueError("The request cannot be verified in this workspace")
            matches = [turn for turn in packet.turn_summaries if turn.micro_id == payload.get("item_id")]
            if len(matches) != 1:
                raise ValueError("Turn evidence changed or was withdrawn. Search again.")
            turn = matches[0]
            current = summary_address(packet, source_path, turn)
            current["turn_digest"] = turn_digest(turn)
            if payload.get("workspace_required"):
                current["workspace_required"] = True
            if payload != current or not turn.provenance or not turn_is_current(turn, retired, project_root):
                raise ValueError("Turn evidence changed or was withdrawn. Search again.")
            return RetrievalHitDetail(
                hit=_hit_from_payload(current, content=turn.summary),
                content=turn.summary,
                metadata={
                    "source_type": source_type, "source_path": source_path,
                    "packet_id": packet.packet_id, "item_id": turn.micro_id,
                    "request": turn.request, "evidence_message_ids": turn.message_ids,
                    "source_ref": turn.provenance.source_ref(), "ended_at": turn.provenance.ended_at,
                },
            )
        if not packet_is_current(packet, retired):
            raise ValueError("Packet contains corrected or withdrawn evidence. Search again for current turns.")
        verify_packet_address(packet, payload)
        payload_json.pop("turn_summaries", None)
        payload_json.pop("workspace_key", None)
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
        if not isinstance(payload_json, dict):
            raise ValueError("Invalid recovery brief")
        if not include_history:
            from .episode_recovery import outdated
            if outdated(project_root, {"session_id": path.stem, **payload_json}):
                raise ValueError("recovery brief is stale; rebuild after corrections")
        episode = None
        if payload.get("episode_id"):
            matches = [e for e in (payload_json.get("episode_recovery") or {}).get("episodes", [])
                       if e.get("id") == payload["episode_id"] and e.get("input_hash") == payload.get("input_hash")
                       and not e.get("superseded") and not e.get("withdrawn")]
            if len(matches) != 1:
                raise ValueError("episode no longer current")
            episode = matches[0]
        # A regenerated brief can be up to date while a saved heading or
        # reference still quotes a withdrawn decision. Never replay that ID.
        current = brief_address(payload_json, source_path, episode)
        if payload != current:
            raise ValueError("Saved recovery brief reference is stale. Search again for current evidence.")
        content = json.dumps(episode or payload_json, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(current, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "session_id": current["session_id"],
                "packet_id": current.get("packet_id", ""),
            },
        )

    if source_type == "promotion_candidate":
        path = _resolve_project_path(project_root, source_path, source_type=source_type)
        candidate = _find_json_list_item(path, "candidate_id", str(payload.get("candidate_id", "")))
        visibility = ProposalVisibility(project_root)
        _ensure_proposal_matches(payload, candidate, str(candidate.get("packet_id", "")), visibility)
        if not include_history and not visibility.candidate_is_current(candidate):
            raise ValueError("Promotion was superseded or its evidence corrected or withdrawn. Use --include-history.")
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
        operation, packet_id = _find_wiki_patch_operation(path, str(payload.get("patch_id", "")))
        if packet_id != str(payload.get("packet_id", "")) or str(operation.get("candidate_id", "")) != str(
            payload.get("candidate_id", "")
        ):
            raise ValueError("Wiki patch hit no longer matches the proposal. Search again for the patch.")
        visibility = ProposalVisibility(project_root)
        _ensure_proposal_matches(payload, operation, packet_id, visibility)
        if not include_history and not visibility.patch_is_current(operation, packet_id):
            raise ValueError("Patch evidence was superseded, corrected or withdrawn. Use --include-history.")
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
        line_index, record = find_applied_patch_record(path, payload)
        visibility = ProposalVisibility(project_root)
        packet_id = str(record.get("packet_id", ""))
        if not payload.get("record_digest") and visibility.legacy_replay_is_ambiguous(record, packet_id):
            raise ValueError("Applied patch hit no longer matches verified evidence. Search again for the patch.")
        if not include_history and not visibility.patch_is_current(record, packet_id, applied=True):
            raise ValueError("Patch evidence was superseded, corrected or withdrawn. Use --include-history.")
        content = json.dumps(record, ensure_ascii=False, indent=2)
        hit = _hit_from_payload(payload, content=_make_snippet(content, _tokenize(content)[:1]))
        return RetrievalHitDetail(
            hit=hit,
            content=content,
            metadata={
                "source_type": source_type,
                "source_path": source_path,
                "line_index": line_index,
                "patch_id": payload.get("patch_id", ""),
                "candidate_id": payload.get("candidate_id", ""),
                "packet_id": payload.get("packet_id", ""),
            },
        )

    if source_type == "conversation":
        content, current = open_passage_with_address(
            str(payload.get("reference", "")), project_root=project_root,
            include_history=include_history, cached_title=str(payload.get("title") or ""),
            passage_digest=str(payload.get("passage_digest") or ""),
            workspace=workspace,
        )
        return RetrievalHitDetail(
            hit=_hit_from_payload(current, content=_make_snippet(content, [])),
            content=content,
            metadata={
                "source_type": source_type, "source_path": current["source_path"], "reference": current["reference"],
            },
        )

    if source_type == "raw_message":
        raise ValueError("Raw message expansion is disabled; use search snippets and provenance for raw hits")

    raise ValueError(f"Unknown retrieval hit source_type={source_type!r}")


def _wiki_address(source_path: str, content: str) -> dict:
    return {
        "source_type": "wiki",
        "source_path": source_path,
        "title": _extract_markdown_title(content) or Path(source_path).stem,
        "provenance": [f"wiki:{source_path}"],
    }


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
        payload = _wiki_address(rel_path, content)
        snippet = _make_snippet(content, terms)
        hits.append(
            RetrievalHit(
                hit_id=encode_hit_id(payload),
                source_type="wiki",
                source_path=rel_path,
                title=payload["title"],
                snippet=snippet,
                score=score,
                provenance=payload["provenance"],
                search_text=content,
            )
        )
    return hits


def _search_raw_messages(
    terms: list[str], project_root: Path, *, retired: dict[str, WithdrawnSession],
) -> list[RetrievalHit]:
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
        if removed := retired.get(session_id):
            if removed.blocks((message_id,), content):
                continue
            if removed.matches_text(title):
                title = session_id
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
                search_text=content,
            )
        )
    return hits



def _ensure_proposal_matches(payload: dict, record: dict, packet_id: str, visibility: ProposalVisibility) -> None:
    digest = payload.get("proposal_digest")
    matches = digest == proposal_digest(record) if digest else not visibility.legacy_replay_is_ambiguous(record, packet_id)
    if not matches:
        raise ValueError("Proposal hit no longer matches verified evidence. Search again for the proposal.")


def _find_json_list_item(path: Path, key: str, value: str) -> dict[str, object]:
    payload = load_json_list(path)
    if payload is None:
        raise ValueError(f"Expected JSON list in {path}")
    for item in payload:
        if isinstance(item, dict) and str(item.get(key, "")) == value:
            return item
    raise KeyError(f"Missing {key}={value!r} in {path}")


def _find_wiki_patch_operation(path: Path, patch_id: str) -> tuple[dict[str, object], str]:
    payload = load_json_object(path)
    if payload is None:
        raise ValueError(f"Expected wiki patch proposal object in {path}")
    for operation in payload.get("operations", []):
        if isinstance(operation, dict) and str(operation.get("patch_id", "")) == patch_id:
            return operation, str(payload.get("packet_id", ""))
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
    "topic_map_path": ("data", "index"),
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
