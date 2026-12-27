"""Opt-in, project-bound retrieval. Unscoped hit text is never returned."""

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path
import re
import time

from .artifact_archive import ARCHIVE_READ_ERRORS
from .knowledge_relevance import KnowledgeQuery
from .memory_pointers import _atom_key, _fingerprint, _hit, _parts, _range, _reverse, _task_title, _version
from .paths import HarnessPaths
from .retrieval_atoms import load_atom_rows
from .retrieval_graph import GraphFilter, GRAPH_DIRECTIONS
from .retrieval_scoring import tokenize_query, make_snippet
from .retrieval_types import RetrievalHit
from .search_index import index_status, query_search_index, fuse_rankings
from .withdrawals import reviewed_evidence

STAGES = ("tree", "relations", "episodes")
CANDIDATES = 50
ROUTES = {
    "time": (r"as of|at the end of|기준|당시|정정|언제", r"correct|supersed|effective|정정|확정|변경"),
    "resume": (
        r"resume|pick up|checkpoint|continue|이어|다시 시작|어디까지|다음 작업",
        r"next|pending|remaining|다음|남은|미완",
    ),
    "reason": (r"why|rationale|reason|왜|이유|근거", r"because|decided|chose|reason|이유|때문|결정"),
    "symbol": (r"error|exception|오류|에러|실패", r"error|exception|recovery|오류|복구"),
}
SYMBOL = re.compile(r"\b(?:[A-Za-z]+[a-z][A-Z][\w]+|[\w]+[_.][\w.]+|[A-Z]{2,}\d+)\b")
DATE_QUESTION = re.compile(r"\b(when|what date|which date)\b|\bdate\s+(?:was|is|did)|언제|날짜|일자", re.I)
DATE_VALUE = re.compile(
    r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d+월\s*\d+일|"
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}\b",
    re.I,
)


def route(query: str) -> str:
    if DATE_QUESTION.search(query):
        return "date"
    for name, (pattern, _) in ROUTES.items():
        if re.search(pattern, query, re.I):
            return name
    return "symbol" if SYMBOL.search(query) else "general"


def _terms(query):
    return list(
        dict.fromkeys(
            re.sub(r"(에서|으로|에는|까지|하고|의|을|를|은|는|이|가)$", "", t.rstrip("."))
            if re.search("[가-힣]", t)
            else t.rstrip(".")
            for t in tokenize_query(query)
        )
    )


def _coverage(text, terms):
    lower = text.casefold()
    return sum(1 for term in terms if term and term in lower)


def _neighbors(version, filters, read, excluded):
    links = defaultdict(list)
    for edge in version.get("relations", []):
        meta = edge["metadata"]
        if meta["status"] != "active" or not filters.allows(edge):
            continue
        a, b = edge["source"], edge["target"]
        if meta["evidence"] in excluded or (b.startswith("episode:") and b[8:] in excluded):
            continue
        if filters.direction in ("both", "out"):
            links[a].append((b, edge))
        if filters.direction in ("both", "in"):
            links[b].append((a, edge))

    def visit(node):
        arcs = links[node]
        if filters.hub_limit is not None and len(arcs) > filters.hub_limit:
            return
        for dest, edge in arcs:
            proof = edge["metadata"]["evidence"]
            if proof and read(proof):
                yield dest, edge["type"], proof

    return visit


def search_memory(
    query: str,
    *,
    root: Path,
    wiki: Path,
    project: str,
    stage: str,
    limit: int,
    backend: str,
    filters: GraphFilter,
    as_of: str | None,
    context_chars: int,
    context_tokens: int | None = None,
    diagnostics: dict | None = None,
) -> list[RetrievalHit]:
    if (
        stage not in STAGES
        or filters.direction not in GRAPH_DIRECTIONS
        or context_chars < 1
        or (context_tokens is not None and context_tokens < 1)
    ):
        raise ValueError("invalid memory retrieval stage, direction or budget")
    if limit <= 0:
        return []
    terms = _terms(query)
    if not terms:
        return []
    started = time.perf_counter()
    version = _version(root, project, None, as_of)
    if not version:
        return []
    reverse = _reverse(version)
    tasks, episodes = version["tasks"], version["episodes"]
    request = KnowledgeQuery.parse(query, include_history=as_of is not None)
    intent = "date" if request.asks_for_date else route(query)
    symbols = {s.casefold() for s in SYMBOL.findall(query)}
    stats = diagnostics if diagnostics is not None else {}
    stats.update(graph_load_ms=(time.perf_counter() - started) * 1000, route=intent, unavailable={}, candidates=0)
    project_paths = HarnessPaths(project_root=root)
    # Keep the project allowlist ahead of lexical scoring. An Atom can have
    # matching text outside this workspace, even in a merged FTS document.
    wanted = defaultdict(set)
    for e in episodes.values():
        for ref in e["atoms"]:
            kind, atom_id = ref.split(":", 1)
            wanted[kind].add(atom_id)
    # Use the same statement rows for withdrawal checks and ranking.
    sources = {kind: load_atom_rows(root, kind) for kind in wanted}
    withdrawals, blocked = reviewed_evidence(project_paths, as_of=as_of, sources=sources)
    catalog = defaultdict(list)
    for kind, ids in wanted.items():
        for row in sources[kind] or ():
            if str(row.get("atom_id") or "") in ids:
                catalog[f"{kind}:{row['atom_id']}"].append(row)
    # Workspace normalization is lexical. Never memoize file resolutions,
    # session contents or authorization across independent searches.
    workspace_parts = lru_cache(maxsize=128)(_parts)
    cache = {}
    directories = {}

    def read(key):
        if key in cache:
            return cache[key]
        episode = episodes[key]
        cache[key] = ""
        reason = "withdrawn"
        if not blocked.intersection(episode["atoms"]):
            try:
                reason, rows = _range(
                    root, episode, version["aliases"], withdrawal=withdrawals.get(episode["session_id"]),
                    directories=directories, workspace_parts=workspace_parts,
                )
                if rows:
                    if _fingerprint(episode, rows) == episode["fingerprint"] and all(
                        _atom_key(root, ref, episode, rows, catalog=catalog) == fingerprint
                        for ref, fingerprint in episode["atoms"].items()
                    ):
                        cache[key] = "\n".join(str(r["content"] or "") for r in rows)
                        return cache[key]
                    reason = "changed"
            except PermissionError:
                reason = "restricted"
            except (KeyError, ValueError, TypeError, *ARCHIVE_READ_ERRORS):
                reason = "unavailable"
        stats["unavailable"][key] = reason
        return ""

    ranks = {}
    if backend != "lexical" and index_status(root, wiki) == "fresh":
        lists = query_search_index(root, terms, limit=CANDIDATES, rank_only=True)
        scoped = [
            [hit for hit in hits if hit.source_type == "atom" and any(r in catalog for r in hit.provenance)]
            for hits in lists
        ]
        for pos, hit in enumerate(fuse_rankings(scoped), 1):
            for ref in hit.provenance:
                if ref in catalog:
                    ranks[ref] = 1 / pos

    scores = {}
    paths = {}
    titles = {task: _task_title(version, task, withdrawals) for task in tasks}

    def task_score(t):
        return _coverage(titles[t] + " " + (tasks[t]["topic"] or ""), terms)

    excluded = set()
    raw_seeded = 0
    for key, episode in episodes.items():
        refs = episode["atoms"]
        if blocked.intersection(refs):
            stats["unavailable"][key] = "withdrawn"
            excluded.add(key)
            continue
        if episode["session_id"] in withdrawals and not read(key):
            excluded.add(key)
            continue
        parents = reverse["episode:" + key]

        parent = max(parents, key=task_score)
        title_score = task_score(parent)
        body = " ".join(str(row.get("text") or row.get("name") or "") for ref in refs for row in catalog[ref])
        # Unlinked passages have no Atom index. Only the last experimental stage
        # can seed a result from their raw message text.
        if stage == "episodes" and not refs and raw_seeded < CANDIDATES:
            body = read(key)
            raw_seeded += 1
        match = _coverage(body, terms)
        fts = max((ranks.get(ref, 0) for ref in refs), default=0)
        if not (title_score or match or fts) or (intent == "date" and not DATE_VALUE.search(body) and not title_score):
            continue
        bonus = 0
        if intent in ROUTES and re.search(ROUTES[intent][1], body, re.I):
            bonus = 3
        if any(s in body.casefold() for s in symbols):
            bonus += 5
        scores[key] = title_score * 3 + match + bonus + fts
        paths[key] = [f"task:{parent}", f"episode:{key}"]

    def ordered():
        return sorted(scores, key=lambda k: (-scores[k], k))[:CANDIDATES]

    if stage != "tree":
        visit = _neighbors(version, filters, read, excluded)
        remaining = min(CANDIDATES, max(0, filters.budget))
        visited = set()
        seeds = [(k, scores[k]) for k in ordered()[:5]]
        for seed, seed_score in seeds:
            if not remaining:
                break
            if not read(seed):
                continue
            for node in [*("task:" + p for p in reverse["episode:" + seed]), "episode:" + seed]:
                if node in visited or not remaining:
                    continue
                visited.add(node)
                for dest, kind, proof in visit(node):
                    if not remaining:
                        break
                    targets = tasks[dest[5:]]["episodes"] if dest.startswith("task:") else [dest[8:]]
                    for target in targets[:CANDIDATES]:
                        if not remaining:
                            break
                        if target == seed or target in excluded:
                            continue
                        value = seed_score * 0.85
                        if value > scores.get(target, 0):
                            remaining -= 1
                            scores[target] = value
                            paths[target] = [node, kind, dest, "evidence:" + proof, "episode:" + target]
    if stage == "episodes":
        for key in ordered()[: max(10, min(limit, CANDIDATES))]:
            raw = read(key)
            if raw:
                scores[key] += _coverage(raw, terms)
    candidates = ordered()
    stats["candidates"] = len(candidates)
    hits = []
    for key in candidates:
        raw = read(key)
        if not raw or (intent == "date" and not DATE_VALUE.search(raw)):
            continue
        task = next(
            (
                node[5:]
                for node in reversed(paths[key])
                if node.startswith("task:") and node[5:] in reverse["episode:" + key]
            ),
            reverse["episode:" + key][0],
        )
        title = titles[task]
        # Related tasks and matching titles can suggest candidates, but
        # can't supply a requested observation, code or approval date.
        evidence = request.focus(raw, title=title, topic=title)
        if not evidence:
            continue
        snippet = make_snippet(evidence, terms)
        title = request.scope.preview_title(title, snippet)
        cost = len(title) + len(snippet)
        if cost > context_chars:
            continue
        e = episodes[key]
        provenance = [
            f"episode:{key}",
            *sorted(e["atoms"]),
            f"session:{e['session_id']}",
            f"route:{intent}",
            "path:" + " → ".join(paths[key]),
        ]
        hit = RetrievalHit(
            _hit(project, key, version["revision"]),
            "episode",
            "",
            title,
            snippet,
            round(scores[key], 6),
            provenance,
        )
        if context_tokens is not None:
            # Upper bound for byte-level tokenizers, including hit IDs and provenance.
            size = len(json.dumps([h.to_dict() for h in [*hits, hit]], ensure_ascii=False, indent=2).encode("utf-8"))
            if size > context_tokens:
                continue
        hits.append(hit)
        context_chars -= cost
        if len(hits) >= limit:
            break
    return hits
