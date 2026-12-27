"""Compare scoped retrieval on the public 0B fixture. Never stage live data.

Use --interleave --repeats 5 (or 10) to measure all five routes in rotated
order per query, with equal position counts. The default remains sequential.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
from pathlib import Path
import platform
import shutil
import sqlite3
from statistics import median
import tempfile

from agent_context_substrate.memory_pointers import import_memory
from agent_context_substrate.atom_lifecycle import inactive_atom_refs
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.memory_search import STAGES
from agent_context_substrate.retrieval import search_knowledge
from agent_context_substrate import retrieval_eval
from agent_context_substrate.retrieval_eval import (
    _percentile,
    _report,
    _run_query,
    load_eval_queries,
    run_retrieval_eval,
)
from agent_context_substrate.retrieval_eval_snapshot import recent_session_hits, stage_snapshot
from agent_context_substrate.search_index import rebuild_search_index
from agent_context_substrate.topic_map import build_topic_map, export_topic_map


CORPUS = Path(__file__).resolve().parents[1] / "tests/fixtures/retrieval_eval_0b"
ROUTES = ("baseline", "recent", *STAGES)
LIMIT = 10


def bind_fixture(root, *, automatic=False):
    """Construct synthetic messages solely from the time-filtered source records.

    Bilingual headings identify workspaces. Only the first/later session notes
    explicitly describe continuation. No query labels or answer IDs are inputs.
    """
    tasks, episodes, links, first, later = [], [], [], {}, {}
    sessions = defaultdict(list)
    inactive = inactive_atom_refs(HarnessPaths(project_root=root))
    workspace = str(root.resolve())
    available = set()
    for line in (root / "data/atoms/claims.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if "claim:" + row["atom_id"] not in inactive:
            sessions[row["session_id"]].append(row)
    raw = root / "data/exports/raw/codex"
    raw.mkdir(parents=True, exist_ok=True)
    for sid, records in sorted(sessions.items()):
        messages = []
        for i, row in enumerate(sorted(records, key=lambda r: r["available_at"]), 1):
            text = row["text"]
            heading = text.partition(":")[0].partition(",")[0]
            if " / " not in heading:
                continue  # separate, unrelated sandbox workspace
            key = f"e{len(episodes)}"
            task = f"t{len(tasks)}"
            messages.append({"id": i, "role": "user", "content": text, "timestamp": row["available_at"]})
            episodes.append(
                {
                    "id": key,
                    "source": "codex",
                    "session_id": sid,
                    "start": i,
                    "end": i,
                    "atoms": ["claim:" + row["atom_id"]],
                    "auto": automatic,
                }
            )
            tasks.append({"id": task, "title": heading, "episodes": [key]})
            if "first session" in text:
                first[heading] = task
            if "later retry" in text:
                later[heading] = (task, key)
            available.add("claim:" + row["atom_id"])
        if messages:
            bundle = {"session": {"id": sid, "source": "codex", "cwd": workspace}, "messages": messages}
            (raw / f"{sid}.json").write_text(json.dumps(bundle), encoding="utf-8")
    for heading, (task, key) in later.items():
        if heading in first:
            links.append({"source": task, "target": first[heading], "type": "continues", "evidence": key})
    import_memory(
        root,
        {"project_id": "fixture", "aliases": [workspace], "tasks": tasks, "episodes": episodes, "relations": links},
        now=datetime(2025, 1, 31, tzinfo=timezone.utc),
    )
    return available


def summary(report):
    return {k: report[k] for k in ("metric_counts", "latency_ms", "mrr", "misses", "wrong_answer_confirmation")}


def benchmark(split, repeats, budget, automatic=False, *, interleave=False):
    if interleave:
        return _benchmark_interleaved(split, repeats, budget, automatic)
    base = run_retrieval_eval(
        CORPUS, split=split, repeats=repeats, backend="hybrid", compare_recent=True, context_chars=budget
    )
    result = {"conditions": base["conditions"], "baseline": summary(base), "recent": summary(base["recent_only"])}
    queries = [q for q in load_eval_queries(CORPUS / "queries.jsonl") if q.split == split]
    (cutoff,) = {q.before for q in queries}
    with tempfile.TemporaryDirectory() as tmp:
        root, wiki, snapshot = stage_snapshot(CORPUS / "project", CORPUS / "wiki", Path(tmp), cutoff=cutoff)
        if snapshot["sha256"] != base["conditions"]["snapshots"][0]["sha256"]:
            raise ValueError("source snapshot mismatch")
        available = bind_fixture(root, automatic=automatic)
        result["conditions"]["episode_mode"] = "automatic" if automatic else "manual"
        rebuild_search_index(root, wiki)
        for stage in STAGES:
            rows, loads, misses = [], [], {}
            for q in queries:
                trace = {}

                def scoped(query, **kwargs):
                    hits = search_knowledge(
                        query,
                        memory_project="fixture",
                        memory_stage=stage,
                        backend="hybrid",
                        context_chars=budget,
                        diagnostics=trace,
                        **kwargs,
                    )
                    loads.append(trace["graph_load_ms"])
                    return hits

                row = _run_query(
                    q, search=scoped, project_root=root, wiki_root=wiki, limit=10, repeats=repeats, extra={}
                )
                rows.append(row)
                if q.targets and not any(ids.intersection(q.targets) for ids in row["ranked_ids"][:5]):
                    misses[q.query_id] = "ranking" if available.intersection(q.targets) else "source_missing"
            report = _report(rows, ks=(5, 10))
            p95 = _percentile(sorted(loads), 95)
            result[stage] = {
                **summary(report),
                "graph_p95_ms": p95,
                "graph_median_ms": median(loads),
                "graph_p95_share": p95 / report["latency_ms"]["p95"],
                "misses_at_5": misses,
                "recall_gain_pp": round(100 * (report["recall@5"] - base["recall@5"]), 2),
                "p95_change_pct": round(100 * (report["latency_ms"]["p95"] / base["latency_ms"]["p95"] - 1), 2),
            }
    return result


def _order(query_ordinal, repeat):
    # Rotate a balanced five-route order. Reverse every second block so ten
    # repeats balance immediate predecessors as well as positions.
    block, offset = divmod(repeat, len(ROUTES))
    indices = (0, 1, 4, 2, 3)
    if block % 2:
        indices = indices[::-1]
    return [ROUTES[(index + query_ordinal + offset) % len(ROUTES)] for index in indices]


def _sample(route, query, root, wiki, budget):
    trace = {}
    if route == "recent":
        def recent(_query, *, limit, **_kwargs):
            return recent_session_hits(root, count=3, limit=limit, context_chars=budget)

        search = recent
    elif route == "baseline":
        search = partial(search_knowledge, backend="hybrid")
    else:
        search = partial(
            search_knowledge, backend="hybrid", memory_project="fixture", memory_stage=route,
            context_chars=budget, diagnostics=trace,
        )
    observed = []

    def capture(text, **kwargs):
        nonlocal observed
        observed = search(text, **kwargs)
        return observed

    # Reuse the evaluator's time bounds, mode, budget, and clock around one
    # search. Retain the same visible signature that it checks across repeats.
    row = _run_query(
        query, search=capture, project_root=root, wiki_root=wiki, limit=LIMIT, repeats=1,
        extra={}, context_chars=budget,
    )
    cutoff = retrieval_eval._parse_before(query.before)
    signature = retrieval_eval._selected(observed, cutoff, {}, budget, LIMIT)
    graph_ms = trace["graph_load_ms"] if route in STAGES else None
    return row, signature, graph_ms


def _code_identity():
    evaluator_path = Path(retrieval_eval.__file__)
    wheel = next((path for path in evaluator_path.parents if path.suffix == ".whl" and path.is_file()), None)
    source = retrieval_eval.__loader__.get_data(str(evaluator_path))
    return {
        "evaluator_sha256": hashlib.sha256(source).hexdigest(),
        "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest() if wheel else None,
    }


def _benchmark_interleaved(split, repeats, budget, automatic):
    if split not in {"development", "holdout"} or budget < 1:
        raise ValueError("interleaved benchmark requires a named split and positive context budget")
    if repeats < len(ROUTES) or repeats % len(ROUTES):
        raise ValueError(f"interleaved repeats must be a positive multiple of {len(ROUTES)}")
    query_bytes = (CORPUS / "queries.jsonl").read_bytes()
    queries = [q for q in retrieval_eval._parse_eval_queries(query_bytes) if q.split == split]
    cutoffs = {q.before for q in queries}
    if len(cutoffs) != 1 or any(q.mode != "knowledge" or q.include_history for q in queries):
        raise ValueError("interleaved benchmark requires a single snapshot cutoff and current knowledge queries")
    code = _code_identity()
    manifest_path = CORPUS / "snapshot.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    rows = {route: [] for route in ROUTES}
    graph_medians = {route: [] for route in STAGES}
    misses = {route: {} for route in STAGES}
    orders = {}
    with tempfile.TemporaryDirectory(prefix="acs-memory-benchmark-") as tmp:
        baseline, wiki, snapshot = stage_snapshot(
            CORPUS / "project", CORPUS / "wiki", Path(tmp), cutoff=next(iter(cutoffs)), manifest=manifest,
        )
        # Add the synthetic episodes in a separate branch of the same source
        # snapshot. The general and recent routes keep their normal inputs.
        scoped = shutil.copytree(baseline, Path(tmp) / "scoped")
        export_topic_map(topic_map=build_topic_map(project_root=baseline, wiki_root=wiki), project_root=baseline)
        available = bind_fixture(scoped, automatic=automatic)
        for root in (baseline, scoped):
            rebuild_search_index(root, wiki)
        for ordinal, query in enumerate(queries):
            first, signatures = {}, {}
            differed = set()
            times = defaultdict(list)
            loads = defaultdict(list)
            orders[query.query_id] = [_order(ordinal, repeat) for repeat in range(repeats)]
            for order in orders[query.query_id]:
                for route in order:
                    root = scoped if route in STAGES else baseline
                    row, signature, graph_ms = _sample(route, query, root, wiki, budget)
                    if route not in first:
                        first[route], signatures[route] = row, signature
                    elif signature != signatures[route]:
                        differed.add(route)
                    times[route].append(row["latency_ms"])
                    if graph_ms is not None:
                        loads[route].append(graph_ms)
            for route in ROUTES:
                row = first[route]
                row.update(latency_ms=median(times[route]), differing_repeats=route in differed)
                rows[route].append(row)
                if route in STAGES:
                    graph_medians[route].append(median(loads[route]))
                    if query.targets and not any(ids.intersection(query.targets) for ids in row["ranked_ids"][:5]):
                        misses[route][query.query_id] = "ranking" if available.intersection(query.targets) else "source_missing"

    reports = {route: _report(samples, ks=(5, LIMIT)) for route, samples in rows.items()}
    result = {route: {**summary(report), "differing_repeat_query_ids": report["differing_repeat_query_ids"]}
              for route, report in reports.items()}
    base_p95 = reports["baseline"]["latency_ms"]["p95"]
    for route in STAGES:
        graph_p95 = _percentile(sorted(graph_medians[route]), 95)
        search_p95 = reports[route]["latency_ms"]["p95"]
        result[route].update(
            graph_p95_ms=graph_p95,
            graph_median_ms=median(graph_medians[route]),
            graph_p95_share=graph_p95 / search_p95 if search_p95 else None,
            misses_at_5=misses[route],
            recall_gain_pp=round(100 * (reports[route]["recall@5"] - reports["baseline"]["recall@5"]), 2),
            p95_change_pct=round(100 * (search_p95 / base_p95 - 1), 2) if base_p95 else None,
        )

    if _code_identity() != code:
        raise ValueError("evaluator or wheel changed during measurement")
    result["conditions"] = {
        "backend": "hybrid", "mode": "knowledge", "split": split, "repeats": repeats, "context_chars": budget,
        "recent_only": {"sessions": 3, "context_chars": budget, "rank_unit": "session"},
        "episode_mode": "automatic" if automatic else "manual", "snapshots": [snapshot],
        "query_sha256": hashlib.sha256(query_bytes).hexdigest(),
        **code,
        "python": platform.python_version(), "sqlite": sqlite3.sqlite_version, "system": platform.platform(),
        "machine": platform.machine(), "processor": platform.processor(), "expansion": "disabled",
        "context_tokens": "unmeasured; chars/4 estimate only", "answer_generation": "not_run",
        "latency_scope": "nearest-rank p95 of per-query median search times, including the initial call",
        "graph_latency_scope": "nearest-rank p95 of per-query median graph load times",
        "measurement_schedule": "interleaved", "route_orders": orders,
        "stable": not any(report["differing_repeat_query_ids"] for report in reports.values()),
    }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=("development", "holdout"), default="development")
    parser.add_argument("--auto", action="store_true", help="Derive the message ranges from the staged sessions")
    parser.add_argument("--interleave", action="store_true", help="Balance all five routes across repeat positions")
    parser.add_argument("--repeats", type=int, help="Default: 3 sequentially or 5 interleaved")
    parser.add_argument("--context-chars", type=int, default=12000)
    args = parser.parse_args()
    repeats = args.repeats if args.repeats is not None else (len(ROUTES) if args.interleave else 3)
    try:
        result = benchmark(args.split, repeats, args.context_chars, args.auto, interleave=args.interleave)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))
    if args.interleave and not result["conditions"]["stable"]:
        raise SystemExit(1)
