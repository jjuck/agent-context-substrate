from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

from ..query_expansion import add_expansion_arguments, expander_from_args
from ..retrieval_eval import compare_to_baseline, quality_metrics, run_retrieval_eval
from ..retrieval_eval_pairs import build_session_pair_queries

# Metrics where a smaller number is better; everything else should not go down.
LOWER_IS_BETTER = ("forbidden_rate",)


def register_retrieval_eval_command(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "eval-retrieval",
        help="Measure search-knowledge quality and latency on a fixed corpus",
        description=(
            "Run the queries in <corpus>/queries.jsonl against a temporary copy of <corpus>/project and "
            "<corpus>/wiki. Reports Recall@k, full-evidence recall, MRR, abstention and p50/p95 latency."
        ),
    )
    parser.add_argument("--corpus", default=None, help="Corpus directory (see retrieval_eval.py for the layout)")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Evaluate the real --project-root and --wiki-root through isolated read-only source snapshots instead of a corpus copy",
    )
    parser.add_argument("--project-root", default=".", help="Project root for --live")
    parser.add_argument("--wiki-root", default=None, help="Wiki root for --live")
    parser.add_argument("--queries", default=None, help="Queries JSONL (default: <corpus>/queries.jsonl)")
    parser.add_argument("--split", choices=["development", "holdout"], default=None)
    parser.add_argument("--compare-recent", action="store_true", help="Compare query-independent recent-session context")
    parser.add_argument("--recent-sessions", type=int, default=3)
    parser.add_argument("--context-chars", type=int, default=12000, help="Shared character budget for both retrieval paths")
    add_expansion_arguments(parser)
    parser.add_argument(
        "--backend",
        choices=["lexical", "hybrid", "auto"],
        default=None,
        help="Search backend to evaluate (hybrid builds the FTS index in the temporary copy)",
    )
    parser.add_argument("--repeats", type=int, default=3, help="Runs per query; latency uses the median")
    parser.add_argument("--baseline", default=None, help="Baseline metrics JSON to compare against")
    parser.add_argument("--write-baseline", default=None, help="Write the quality metrics (no latency) to this file")
    parser.add_argument("--fail-on-regression", action="store_true", help="Exit 1 if any metric is worse than baseline")
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON")


def register_build_retrieval_eval_command(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    add_project_root_argument: Any,
) -> None:
    parser = subparsers.add_parser(
        "build-retrieval-eval",
        help="Build eval queries from consecutive real sessions in the same workspace",
        description=(
            "For each pair of sessions A then B in the same folder, use B's first request as the query and "
            "expect hits from A. Writes queries.jsonl for eval-retrieval --live --queries."
        ),
    )
    add_project_root_argument(parser)
    parser.add_argument("--output", required=True, help="Where to write the queries JSONL")
    parser.add_argument("--max-pairs", type=int, default=60, help="Newest pairs to keep (default 60)")
    parser.add_argument("--max-gap-days", type=float, default=14.0, help="Skip pairs further apart than this")


def handle_build_retrieval_eval_command(*, args: Any) -> int:
    queries = build_session_pair_queries(
        Path(args.project_root).resolve(), max_pairs=args.max_pairs, max_gap_days=args.max_gap_days
    )
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("".join(json.dumps(query, ensure_ascii=False) + "\n" for query in queries), encoding="utf-8")
    print(f"wrote {len(queries)} session-pair queries to {output}")
    return 0


def handle_eval_retrieval_command(*, args: Any) -> int:
    if args.live:
        if not args.wiki_root:
            print("--live needs --wiki-root")
            return 2
        corpus = Path(args.project_root).resolve()
    elif args.corpus:
        corpus = Path(args.corpus)
    else:
        print("Give --corpus, or --live with --project-root and --wiki-root")
        return 2
    expander = expander_from_args(args, project_root=Path(args.project_root).resolve() if args.live else corpus)
    report = run_retrieval_eval(
        corpus,
        repeats=args.repeats,
        backend=args.backend,
        queries_path=args.queries,
        live=args.live,
        wiki_root=args.wiki_root,
        expander=expander,
        split=args.split, compare_recent=args.compare_recent,
        recent_sessions=args.recent_sessions, context_chars=args.context_chars,
    )
    if expander is not None:
        report["expansion"] = {"mode": args.expand, "llm_calls": expander.calls, "failures": expander.failures}
    if args.compare_recent and not args.json:
        print("recent_only=" + json.dumps(quality_metrics(report["recent_only"]), sort_keys=True))
    unstable = report["differing_repeat_query_ids"] or report.get("recent_only", {}).get("differing_repeat_query_ids")
    if args.write_baseline and not unstable:
        Path(args.write_baseline).write_text(
            json.dumps(quality_metrics(report), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    comparison = _compare(report, Path(args.baseline)) if args.baseline else None
    if args.json:
        if comparison is not None:
            report = {**report, "baseline_comparison": comparison}
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for key, value in quality_metrics(report).items():
            if "/" not in key:
                print(f"{key}={value}")
        print(f"latency_ms_p50={report['latency_ms']['p50']} latency_ms_p95={report['latency_ms']['p95']}")
        print(f"misses={','.join(report['misses']) or '-'}")
        if unstable:
            print(f"unstable_repeats={','.join(unstable)}")
        if comparison is not None:
            for key, change in comparison["deltas"].items():
                print(f"delta {key}: {change['baseline']} -> {change['current']}")
            print(f"regressions={','.join(comparison['regressions']) or '-'}")
    if unstable and (args.fail_on_regression or args.write_baseline):
        return 1
    if comparison is None:
        return 0
    return 1 if comparison["regressions"] and args.fail_on_regression else 0


def _compare(report: dict[str, Any], baseline_path: Path) -> dict[str, Any]:
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    regressions: list[str] = []
    deltas: dict[str, dict[str, float]] = {}
    for key, before, after in compare_to_baseline(report, baseline):
        if before is None or math.isnan(after):
            continue
        worse = after > before if any(token in key for token in LOWER_IS_BETTER) else after < before
        if worse:
            regressions.append(key)
        if before != after:
            deltas[key] = {"baseline": before, "current": after}
    return {"baseline": str(baseline_path), "regressions": regressions, "deltas": deltas}
