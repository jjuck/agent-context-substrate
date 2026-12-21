"""Compare scoped retrieval on the public 0B fixture. Never stage live data."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
from statistics import median
import tempfile

from agent_context_substrate.memory_pointers import import_memory
from agent_context_substrate.atom_lifecycle import inactive_atom_refs
from agent_context_substrate.paths import HarnessPaths
from agent_context_substrate.memory_search import STAGES
from agent_context_substrate.retrieval import search_knowledge
from agent_context_substrate.retrieval_eval import (
    _percentile,
    _report,
    _run_query,
    load_eval_queries,
    run_retrieval_eval,
)
from agent_context_substrate.retrieval_eval_snapshot import stage_snapshot
from agent_context_substrate.search_index import rebuild_search_index


CORPUS = Path(__file__).resolve().parents[1] / "tests/fixtures/retrieval_eval_0b"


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


def benchmark(split, repeats, budget, automatic=False):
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=("development", "holdout"), default="development")
    parser.add_argument("--auto", action="store_true", help="Derive the message ranges from the staged sessions")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--context-chars", type=int, default=12000)
    args = parser.parse_args()
    print(json.dumps(benchmark(args.split, args.repeats, args.context_chars, args.auto), indent=2))
