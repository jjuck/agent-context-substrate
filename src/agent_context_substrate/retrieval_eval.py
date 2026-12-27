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
it. ``before`` (ISO time) excludes future and undated material before indexing.
Legacy ``as_of`` remains a lifecycle filter; use ``before`` for snapshot isolation.
Such sets run with ``live=True`` against isolated copies of read-only sources.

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
import hashlib
import json
import math
import platform
import sqlite3
import tempfile
import time

from .query_expansion import QueryExpander, search_with_expansions
from .retrieval import search_knowledge
from .retrieval_eval_pairs import session_ids_in, load_session_infos
from .retrieval_types import RetrievalHit
from .retrieval_eval_snapshot import stage_snapshot, recent_session_hits
from .search_index import rebuild_search_index
from .topic_map import build_topic_map, export_topic_map

SearchFn = Callable[..., list[RetrievalHit]]
RepeatHook = Callable[[str, str, str, int], None]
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
    task_id: str | None = None
    split: str | None = None
    forbidden_conclusions: list[str] = field(default_factory=list)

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
            task_id=payload.get("task_id"),
            split=payload.get("split"),
            forbidden_conclusions=[str(item) for item in payload.get("forbidden_conclusions", [])],
        )
        if query.abstain == bool(query.targets):
            raise ValueError(f"query {query.query_id}: give either expected ids/sessions or abstain=true")
        return query


def load_eval_queries(path: Path) -> list[EvalQuery]:
    return _parse_eval_queries(path.read_bytes())


def _parse_eval_queries(data: bytes) -> list[EvalQuery]:
    queries = [
        EvalQuery.from_dict(json.loads(line)) for line in data.decode("utf-8").splitlines() if line.strip()
    ]
    ids = [query.query_id for query in queries]
    if len(ids) != len(set(ids)):
        raise ValueError("query ids must be unique")
    tasks: dict[str, str] = {}
    for query in queries:
        if query.split is not None:
            if query.split not in {"development", "holdout"} or not query.task_id:
                raise ValueError("split queries require a task_id and development/holdout split")
            previous = tasks.setdefault(query.task_id, query.split)
            if previous != query.split:
                raise ValueError(f"task {query.task_id} leaks across evaluation splits")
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
    split: str | None = None,
    compare_recent: bool = False,
    recent_sessions: int = 3,
    context_chars: int = 12000,
    repeat_hook: RepeatHook | None = None,
) -> dict[str, Any]:
    """Evaluate isolated copies of a corpus, or live read-only project sources.

    ``expander`` turns on query expansion: each query's rewrites are searched too and
    fused with RRF (the rewrite itself is not timed).

    A repeat hook receives phase, route, query ID and zero-based repeat index.
    Both callbacks run outside the timer, including on the first search.
    """

    if repeats < 1 or not ks or min(ks) < 1 or recent_sessions < 1 or context_chars < 1:
        raise ValueError("repeats, ks, recent_sessions and context_chars must be positive")
    corpus = Path(corpus_dir)
    query_file = Path(queries_path) if queries_path else corpus / "queries.jsonl"
    query_bytes = query_file.read_bytes()
    queries = _parse_eval_queries(query_bytes)
    if split not in {None, "development", "holdout"}:
        raise ValueError("split must be development or holdout")
    if split:
        queries = [query for query in queries if query.split == split]
        if not queries:
            raise ValueError(f"no queries in split {split}")
    if live and wiki_root is None:
        raise ValueError("live evaluation needs the wiki root")
    project_source = corpus if live else corpus / "project"
    wiki_source = Path(wiki_root) if live else corpus / "wiki"
    manifest_path = corpus / "snapshot.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    extra = {"backend": backend} if backend else {}
    results, recent_results, snapshots = [], [], []
    # Each cutoff has its own immutable tree. All derived state is built only
    # after filtering; future content cannot affect graph edges or FTS ranking.
    groups: dict[str | None, list[EvalQuery]] = {}
    for query in queries:
        groups.setdefault(query.before, []).append(query)
    session_infos = load_session_infos(corpus) if live else []
    session_ends = {info.session_id.lower(): info.ended_at for info in session_infos}
    session_starts = {info.session_id.lower(): info.started_at for info in session_infos}
    with tempfile.TemporaryDirectory(prefix="acs-retrieval-eval-") as scratch:
        for index, (cutoff, group) in enumerate(groups.items()):
            project_root, staged_wiki, snapshot = stage_snapshot(
                project_source,
                wiki_source,
                Path(scratch) / str(index),
                cutoff=cutoff,
                manifest=manifest,
                session_ends=session_ends,
            )
            snapshots.append(snapshot)
            export_topic_map(
                topic_map=build_topic_map(project_root=project_root, wiki_root=staged_wiki), project_root=project_root
            )
            if backend in {"auto", "hybrid"}:
                rebuild_search_index(project_root, staged_wiki)
            starts = session_starts if cutoff else {}
            for query in group:
                expansions = expander(query.query) if expander is not None else []
                results.append(
                    _run_query(
                        query,
                        search=search,
                        project_root=project_root,
                        wiki_root=staged_wiki,
                        limit=max(ks),
                        repeats=repeats,
                        extra=extra,
                        expansions=expansions,
                        session_starts=starts,
                        context_chars=context_chars,
                        repeat_hook=repeat_hook,
                    )
                )
                if compare_recent:

                    def recent_search(_query, **kwargs):
                        return recent_session_hits(
                            project_root,
                            count=recent_sessions,
                            limit=kwargs["limit"],
                            context_chars=context_chars,
                            session_ends=session_ends,
                        )

                    recent_results.append(
                        _run_query(
                            query,
                            search=recent_search,
                            project_root=project_root,
                            wiki_root=staged_wiki,
                            limit=max(ks),
                            repeats=repeats,
                            extra={},
                            session_starts=starts,
                            context_chars=context_chars,
                            repeat_hook=repeat_hook,
                            route="recent_only",
                        )
                    )
    report = _report(results, ks=ks)
    report["conditions"] = {
        "backend": backend or "auto",
        "split": split or "all",
        "repeats": repeats,
        "query_sha256": hashlib.sha256(query_bytes).hexdigest(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "machine": platform.machine(),
        "system": platform.platform(),
        "processor": platform.processor(),
        "latency_scope": "median search only; snapshot/index build and expansion excluded",
        "expansion": "enabled" if expander else "disabled",
        "snapshots": snapshots,
        "context_chars": context_chars,
        "context_tokens": "unmeasured; chars/4 estimate only",
        "answer_generation": "not_run",
        "wrong_answer_confirmation": "unmeasured_requires_answer_review",
    }
    if compare_recent:
        report["recent_only"] = _report(recent_results, ks=ks)
        report["conditions"]["recent_only"] = {
            "sessions": recent_sessions,
            "context_chars": context_chars,
            "ranking": "newest_session_first_query_independent",
            "rank_unit": "session",
        }
    if live:
        for section in [report, *([report["recent_only"]] if compare_recent else [])]:
            for row in section["per_query"]:
                row["ranked_evidence"] = [
                    ["sha256:" + hashlib.sha256(ref.encode()).hexdigest() for ref in evidence]
                    for evidence in row["ranked_evidence"]
                ]
        report["conditions"]["evidence_ids"] = "sha256 anonymized for live sources"
    return report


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
    context_chars: int = 12000,
    repeat_hook: RepeatHook | None = None,
    route: str = "search",
) -> dict[str, Any]:
    timings: list[float] = []
    cutoff = _parse_before(query.before)
    # Hits from later sessions are dropped after the search, so ask for more of them.
    fetch = limit * 3 if cutoff is not None and session_starts else limit
    kwargs = dict(
        project_root=project_root,
        wiki_root=wiki_root,
        mode=query.mode,
        graph_depth=query.graph_depth,
        include_history=query.include_history,
        as_of=query.as_of,
        **extra,
    )
    first = None
    differed = False
    for repeat in range(max(1, repeats)):
        if repeat_hook:
            repeat_hook("before", route, query.query_id, repeat)
        started = time.perf_counter()
        if expansions:
            hits = search_with_expansions(query.query, expansions=expansions, limit=fetch, search=search, **kwargs)
        else:
            hits = search(query.query, limit=fetch, **kwargs)
        timings.append((time.perf_counter() - started) * 1000)
        if repeat_hook:
            repeat_hook("after", route, query.query_id, repeat)
        # Compare only the evidence which would reach the consumer. A cold
        # miss must not disappear just because the final warm search hit.
        selected = _selected(hits, cutoff, session_starts or {}, context_chars, limit)
        if first is None:
            first = selected
        elif first != selected:
            differed = True
    ranked_ids, supplied_chars, _ = first
    return {
        "query": query,
        "ranked_ids": ranked_ids,
        "latency_ms": median(timings),
        "context_chars": supplied_chars,
        "differing_repeats": differed,
    }


def _selected(hits: list[RetrievalHit], cutoff, session_starts: dict[str, Any], context_chars: int, limit: int):
    ranked_ids: list[set[str]] = []
    supplied_chars = 0
    visible = []
    for hit in hits:
        ids = hit_ids(hit)
        sessions = session_ids_in([getattr(hit, "hit_id", ""), getattr(hit, "source_path", ""), *ids])
        if cutoff is not None and any(
            (start := session_starts.get(session)) is not None and start >= cutoff for session in sessions
        ):
            continue
        size = len(getattr(hit, "title", "")) + len(getattr(hit, "snippet", ""))
        if supplied_chars + size > context_chars:
            continue
        supplied_chars += size
        ranked_ids.append(ids | {f"session:{session}" for session in sessions})
        visible.append((getattr(hit, "hit_id", ""), getattr(hit, "title", ""), getattr(hit, "snippet", "")))
        if len(ranked_ids) >= limit:
            break
    # Keep the compared text local, especially when replaying private sources.
    return ranked_ids, supplied_chars, visible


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
                1.0
                if _found_within(item["ranked_ids"], item["query"].targets, k) == set(item["query"].targets)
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
    report["differing_repeat_query_ids"] = [row["query"].query_id for row in results if row.get("differing_repeats")]
    if abstaining:
        report["abstain_accuracy"] = _mean(1.0 if not item["ranked_ids"] else 0.0 for item in abstaining)
    latencies = sorted(result["latency_ms"] for result in results)
    report["latency_ms"] = {"p50": _percentile(latencies, 50), "p95": _percentile(latencies, 95)}
    categories = sorted({result["query"].category for result in answerable})
    report["by_category"] = {
        category: metrics([item for item in answerable if item["query"].category == category])
        for category in categories
    }
    report["misses"] = sorted(
        item["query"].query_id for item in answerable if _first_rank(item["ranked_ids"], item["query"].targets) is None
    )
    # Fractions retain explicit numerators and denominators; reciprocal-rank
    # sums are not rounded until presentation. Missing answer review is not zero.
    counts = {}
    for k in ks:
        counts[f"recall@{k}"] = {
            "numerator": sum(bool(_found_within(i["ranked_ids"], i["query"].targets, k)) for i in answerable),
            "denominator": len(answerable),
        }
        counts[f"full_recall@{k}"] = {
            "numerator": sum(
                _found_within(i["ranked_ids"], i["query"].targets, k) == set(i["query"].targets) for i in answerable
            ),
            "denominator": len(answerable),
        }
    counts["mrr"] = {
        "numerator": sum(
            1 / rank if (rank := _first_rank(i["ranked_ids"], i["query"].targets)) else 0 for i in answerable
        ),
        "denominator": len(answerable),
    }
    counts["abstain_accuracy"] = {
        "numerator": sum(not i["ranked_ids"] for i in abstaining),
        "denominator": len(abstaining),
    }
    guarded = [i for i in answerable if i["query"].forbidden]
    counts[f"forbidden_rate@{max_k}"] = {
        "numerator": sum(bool(_found_within(i["ranked_ids"], i["query"].forbidden, max_k)) for i in guarded),
        "denominator": len(guarded),
    }
    report["metric_counts"] = counts
    report["wrong_answer_confirmation"] = {
        "numerator": None,
        "denominator": 0,
        "status": "unmeasured_no_answer_generation",
    }
    report["per_query"] = [
        {
            "id": i["query"].query_id,
            "task_id": i["query"].task_id,
            "split": i["query"].split,
            "category": i["query"].category,
            "ranked_evidence": [sorted(ids) for ids in i["ranked_ids"]],
            "context_chars": i.get("context_chars", 0),
            "estimated_context_tokens": math.ceil(i.get("context_chars", 0) / 4),
            "forbidden_conclusions": i["query"].forbidden_conclusions,
        }
        for i in results
    ]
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
