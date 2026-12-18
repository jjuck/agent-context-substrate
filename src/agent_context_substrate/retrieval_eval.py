"""Reproducible retrieval evaluation over a fixed corpus (issue #11, B0).

Corpus layout::

    <corpus>/project/   project root (data/atoms, data/exports, ...)
    <corpus>/wiki/      wiki root
    <corpus>/queries.jsonl

Each query line: ``id``, ``category``, ``query`` and either ``expected`` (hit ids that
answer it) or ``"abstain": true`` (nothing should be returned). Optional: ``forbidden``
(ids that must not reach the top k, e.g. superseded knowledge), ``mode``, ``as_of``,
``include_history``, ``graph_depth``.

Session-pair queries (built from real data by ``build-retrieval-eval``) instead give
``expected_sessions``: any hit whose provenance names one of those sessions answers
it. ``before`` (ISO time) drops hits from sessions that started at or after it, so
the later session does not find itself. Such sets run with ``live=True`` against the
real project and wiki, which are only read.

A hit id is any provenance entry of a hit (``wiki:<path>``, ``claim:<atom_id>``, ...);
topic-map node provenance also counts as the bare node id. The corpus is copied to a
temporary directory and the topic map is rebuilt there, so evaluation never writes
into the fixture.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Any
import json
import math
import shutil
import tempfile
import time

from .query_expansion import QueryExpander, search_with_expansions
from .retrieval import search_knowledge
from .retrieval_eval_pairs import session_ids_in, session_start_times
from .retrieval_types import RetrievalHit
from .search_index import rebuild_search_index
from .topic_map import build_topic_map, export_topic_map

SearchFn = Callable[..., list[RetrievalHit]]
DEFAULT_KS = (5, 10)


@dataclass(frozen=True)
class EvalQuery:
    query_id: str
    category: str
    query: str
    expected: list[str] = field(default_factory=list)
    forbidden: list[str] = field(default_factory=list)
    abstain: bool = False
    mode: str = "knowledge"
    as_of: str | None = None
    include_history: bool = False
    graph_depth: int = 0
    expected_sessions: list[str] = field(default_factory=list)
    before: str | None = None

    @property
    def targets(self) -> list[str]:
        """Ids that answer the query: explicit hit ids plus ``session:<id>`` for expected sessions."""

        return [*self.expected, *(f"session:{session.lower()}" for session in self.expected_sessions)]

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "EvalQuery":
        query = cls(
            query_id=str(payload["id"]),
            category=str(payload.get("category") or "general"),
            query=str(payload["query"]),
            expected=[str(item) for item in payload.get("expected", [])],
            forbidden=[str(item) for item in payload.get("forbidden", [])],
            abstain=bool(payload.get("abstain", False)),
            mode=str(payload.get("mode") or "knowledge"),
            as_of=payload.get("as_of"),
            include_history=bool(payload.get("include_history", False)),
            graph_depth=int(payload.get("graph_depth", 0)),
            expected_sessions=[str(item) for item in payload.get("expected_sessions", [])],
            before=payload.get("before"),
        )
        if query.abstain == bool(query.targets):
            raise ValueError(f"query {query.query_id}: give either expected ids/sessions or abstain=true")
        return query


def load_eval_queries(path: Path) -> list[EvalQuery]:
    queries = [
        EvalQuery.from_dict(json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    ids = [query.query_id for query in queries]
    if len(ids) != len(set(ids)):
        raise ValueError("query ids must be unique")
    return queries


def hit_ids(hit: RetrievalHit) -> set[str]:
    ids: set[str] = set()
    for item in hit.provenance:
        ids.add(item)
        if item.startswith("topic-map-node:"):
            ids.add(item.removeprefix("topic-map-node:"))
    return ids


def run_retrieval_eval(
    corpus_dir: Path | str,
    *,
    search: SearchFn = search_knowledge,
    ks: tuple[int, ...] = DEFAULT_KS,
    repeats: int = 3,
    backend: str | None = None,
    queries_path: Path | str | None = None,
    live: bool = False,
    wiki_root: Path | str | None = None,
    expander: QueryExpander | None = None,
) -> dict[str, Any]:
    """Evaluate a corpus copy, or with ``live=True`` the project at ``corpus_dir`` in place.

    ``expander`` turns on query expansion: each query's rewrites are searched too and
    fused with RRF (the rewrite itself is not timed).
    """

    corpus = Path(corpus_dir)
    queries = load_eval_queries(Path(queries_path) if queries_path else corpus / "queries.jsonl")
    max_k = max(ks)
    extra = {"backend": backend} if backend else {}
    if live:
        if wiki_root is None:
            raise ValueError("live evaluation needs the wiki root")
        results = _run_queries(
            queries, search=search, project_root=corpus, wiki_root=Path(wiki_root), limit=max_k,
            repeats=repeats, extra=extra, expander=expander,
        )
        return _report(results, ks=ks)
    with tempfile.TemporaryDirectory(prefix="acs-retrieval-eval-") as scratch:
        project_root, staged_wiki = _stage_corpus(corpus, Path(scratch))
        if backend in {"auto", "hybrid"}:
            rebuild_search_index(project_root, staged_wiki)
        results = _run_queries(
            queries, search=search, project_root=project_root, wiki_root=staged_wiki, limit=max_k,
            repeats=repeats, extra=extra, expander=expander,
        )
    return _report(results, ks=ks)


def _run_queries(
    queries: list[EvalQuery],
    *,
    search: SearchFn,
    project_root: Path,
    wiki_root: Path,
    limit: int,
    repeats: int,
    extra: dict[str, Any],
    expander: QueryExpander | None,
) -> list[dict[str, Any]]:
    starts = session_start_times(project_root) if any(query.before for query in queries) else {}
    results = []
    for query in queries:
        expansions = expander(query.query) if expander is not None else []
        results.append(
            _run_query(
                query, search=search, project_root=project_root, wiki_root=wiki_root, limit=limit,
                repeats=repeats, extra=extra, expansions=expansions, session_starts=starts,
            )
        )
    return results


def _stage_corpus(corpus: Path, scratch: Path) -> tuple[Path, Path]:
    project_root = scratch / "project"
    wiki_root = scratch / "wiki"
    for name, target in (("project", project_root), ("wiki", wiki_root)):
        source = corpus / name
        if source.exists():
            shutil.copytree(source, target)
        else:
            target.mkdir(parents=True)
    export_topic_map(topic_map=build_topic_map(project_root=project_root, wiki_root=wiki_root), project_root=project_root)
    return project_root, wiki_root


def _run_query(
    query: EvalQuery,
    *,
    search: SearchFn,
    project_root: Path,
    wiki_root: Path,
    limit: int,
    repeats: int,
    extra: dict[str, Any],
    expansions: list[str] | None = None,
    session_starts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    timings: list[float] = []
    hits: list[RetrievalHit] = []
    cutoff = _parse_before(query.before)
    # Hits from later sessions are dropped after the search, so ask for more of them.
    fetch = limit * 3 if cutoff is not None else limit
    kwargs = dict(
        project_root=project_root,
        wiki_root=wiki_root,
        mode=query.mode,
        graph_depth=query.graph_depth,
        include_history=query.include_history,
        as_of=query.as_of,
        **extra,
    )
    for _ in range(max(1, repeats)):
        started = time.perf_counter()
        if expansions:
            hits = search_with_expansions(query.query, expansions=expansions, limit=fetch, search=search, **kwargs)
        else:
            hits = search(query.query, limit=fetch, **kwargs)
        timings.append((time.perf_counter() - started) * 1000)
    ranked_ids: list[set[str]] = []
    for hit in hits:
        ids = hit_ids(hit)
        sessions = session_ids_in([getattr(hit, "hit_id", ""), getattr(hit, "source_path", ""), *ids])
        if cutoff is not None and any(
            (start := (session_starts or {}).get(session)) is not None and start >= cutoff for session in sessions
        ):
            continue
        ranked_ids.append(ids | {f"session:{session}" for session in sessions})
    return {"query": query, "ranked_ids": ranked_ids[:limit], "latency_ms": median(timings)}


def _parse_before(value: str | None):
    if not value:
        return None
    from datetime import datetime, timezone

    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _first_rank(ranked_ids: list[set[str]], expected: list[str]) -> int | None:
    for rank, ids in enumerate(ranked_ids, start=1):
        if ids.intersection(expected):
            return rank
    return None


def _found_within(ranked_ids: list[set[str]], wanted: list[str], k: int) -> set[str]:
    found: set[str] = set()
    for ids in ranked_ids[:k]:
        found.update(ids.intersection(wanted))
    return found


def _report(results: list[dict[str, Any]], *, ks: tuple[int, ...]) -> dict[str, Any]:
    answerable = [result for result in results if not result["query"].abstain]
    abstaining = [result for result in results if result["query"].abstain]
    max_k = max(ks)

    def metrics(items: list[dict[str, Any]]) -> dict[str, float]:
        out: dict[str, float] = {}
        if not items:
            return out
        for k in ks:
            out[f"recall@{k}"] = _mean(
                1.0 if _found_within(item["ranked_ids"], item["query"].targets, k) else 0.0 for item in items
            )
            out[f"full_recall@{k}"] = _mean(
                1.0 if _found_within(item["ranked_ids"], item["query"].targets, k) == set(item["query"].targets)
                else 0.0
                for item in items
            )
        out["mrr"] = _mean(
            1.0 / rank if (rank := _first_rank(item["ranked_ids"], item["query"].targets)) else 0.0 for item in items
        )
        guarded = [item for item in items if item["query"].forbidden]
        if guarded:
            out[f"forbidden_rate@{max_k}"] = _mean(
                1.0 if _found_within(item["ranked_ids"], item["query"].forbidden, max_k) else 0.0 for item in guarded
            )
        return out

    report: dict[str, Any] = {"queries": len(results), "answerable": len(answerable), **metrics(answerable)}
    if abstaining:
        report["abstain_accuracy"] = _mean(1.0 if not item["ranked_ids"] else 0.0 for item in abstaining)
    latencies = sorted(result["latency_ms"] for result in results)
    report["latency_ms"] = {"p50": _percentile(latencies, 50), "p95": _percentile(latencies, 95)}
    categories = sorted({result["query"].category for result in answerable})
    report["by_category"] = {
        category: metrics([item for item in answerable if item["query"].category == category]) for category in categories
    }
    report["misses"] = sorted(
        item["query"].query_id for item in answerable if _first_rank(item["ranked_ids"], item["query"].targets) is None
    )
    return report


def quality_metrics(report: dict[str, Any]) -> dict[str, float]:
    """Machine-independent numbers (no latency) for baselines and regression checks."""

    flat = {key: value for key, value in report.items() if isinstance(value, float)}
    for category, values in report.get("by_category", {}).items():
        flat.update({f"{category}/{key}": value for key, value in values.items()})
    return {key: round(value, 4) for key, value in sorted(flat.items())}


def compare_to_baseline(report: dict[str, Any], baseline: dict[str, float]) -> list[tuple[str, float | None, float]]:
    current = quality_metrics(report)
    keys = sorted(set(current) | set(baseline))
    return [(key, baseline.get(key), current.get(key, math.nan)) for key in keys]


def _mean(values) -> float:
    items = list(values)
    return sum(items) / len(items) if items else 0.0


def _percentile(sorted_values: list[float], percentile: int) -> float:
    if not sorted_values:
        return 0.0
    index = max(0, math.ceil(percentile / 100 * len(sorted_values)) - 1)
    return round(sorted_values[index], 3)
